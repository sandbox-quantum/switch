"""Starting an install: the authenticated leg, and the only one that picks a tenant.

The endpoint answers with a URL rather than a redirect. The install has to
begin in a top-level browser window on the platform's own domain, and a
redirect from an XHR the operator's dashboard made would be followed by the
XHR, not by the window. Handing the URL back and letting the page navigate is
the shape that works.

**Who may act depends on how the platform installs.** An OAuth install creates
a connection, and connections are a tenant admin's. A claim-based platform
(Telegram) shares one connection per organisation across every chat claimed, so
one chat is a room: an admin connects the first, which turns the platform on,
and after that members connect chats, and see and disconnect the ones whose
room they may read and write — every chat, until someone makes its room
private. Turning it off again is deleting that connection, which is an
admin's. Every check for an OAuth
platform is the tenant-admin check `require_tenant_admin` makes, read here as
`get_tenant_is_admin` so a route that serves both kinds of platform can tell
them apart.

**A linked platform** (Signal) is installed by linking Switch as a device of
the phone that holds the account (`device_links.py`): an admin asks for a QR
code, scans it, and polls the link until the connection appears. Its routes
are generic over the platform, admin only like OAuth, and answer 404 for a
platform this server does not install that way or does not offer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import room_policy
from switch_core.authz import Principal
from switch_core.bridges.collaboration.device_links import (
    DeviceLinks,
    LinkBusy,
    LinkNotFound,
    LinkRateLimited,
    LinkRefused,
    LinkStatus,
    LinkTarget,
    LinkUnreachable,
    LinkView,
    OwnConnection,
    OwnDaemon,
)
from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import MessagingInstallService
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import MessagingInstall, Room, User, require_tenant_id
from switch_core.db.stores.messaging_install_store import (
    MessagingInstallNotFound,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import (
    get_collab_lifecycle,
    get_device_links,
    get_install_service,
    get_room_store,
    get_session,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class InstallStart(BaseModel):
    authorize_url: str


class ClaimablePlatform(BaseModel):
    """A claim-based platform, and what this caller may do with it.

    Computed here because the split between an admin's action and a member's
    depends on whether the organisation has a connection yet.
    """

    platform: str
    # The organisation already has a connection, so a chat is a room.
    connected: bool
    can_add_chat: bool


class InstallablePlatforms(BaseModel):
    # OAuth platforms, offered to a tenant admin only.
    platforms: list[str]
    claimable: list[ClaimablePlatform]
    # Platforms installed by linking a phone, offered to a tenant admin only.
    linkable: list[str]


class OwnDaemonBody(BaseModel):
    daemon_url: str
    daemon_secret: str | None


class LinkStart(BaseModel):
    # Neither links against the server's own app. A daemon links the
    # workspace's own instead; an own connection's id links its account
    # again on the daemon stored on it.
    own_daemon: OwnDaemonBody | None = None
    own_bridge_id: str | None = None


class LinkStartedBody(BaseModel):
    id: str
    status: LinkStatus
    qr_svg: str
    expires_at: datetime


class LinkedAccountBody(BaseModel):
    number: str | None
    aci: str


class LinkConfirmationBody(BaseModel):
    code: str
    confirmed: bool


class LinkStatusBody(BaseModel):
    id: str
    status: LinkStatus
    expires_at: datetime
    error: str | None
    account: LinkedAccountBody | None
    bridge_id: str | None
    confirmation: LinkConfirmationBody | None


class ClaimStart(BaseModel):
    """A link that adds the bot to a group and claims it, its bare code, and
    the bot's handle for adding it to a channel by hand."""

    url: str
    code: str
    bot_handle: str


class InstalledApp(BaseModel):
    """One install as an operator needs to see it.

    No token and nothing derived from one. `status` and `ended_at` are the
    point of the shape rather than decoration: an operator looks at this list
    because a bridge stopped working, and "disconnected" and "revoked" are the
    difference between a decision someone here made and news from the
    platform.
    """

    id: str
    platform: str
    external_workspace_id: str
    # What a person calls it — a chat's room, or the workspace an OAuth
    # install came from — while it still has one. An ended install is shown by
    # its id, and so is a chat whose room the caller may not see: an admin
    # sees every chat, and no private room's name through it.
    name: str | None
    status: str
    scopes: str
    bridge_id: str | None
    installed_at: datetime
    ended_at: datetime | None
    # Whether the caller may disconnect it (`_disconnect_refusal`). An ended
    # one may still be: disconnecting it again answers it as it is, and
    # whether there is anything left to disconnect is `status`.
    can_disconnect: bool


class DisconnectedApp(InstalledApp):
    """An install just disconnected, and what disconnecting it left that
    Switch has not removed, in words for the admin; None when nothing is
    (`MessagingInstallService.disconnect`)."""

    left_behind: str | None


class InstalledApps(BaseModel):
    installs: list[InstalledApp]


def _require_installs(
    service: MessagingInstallService | None,
) -> MessagingInstallService:
    """Refuse rather than pretend when this deployment registered no app.

    Most deployments will register none — the self-hosted path is an operator
    registering their own app and pasting the token in — so this is an ordinary
    answer and not an error condition. It is still a refusal: a deployment that
    offered the button and then failed at the platform would be worse.
    """
    if service is None:
        raise HTTPException(
            status_code=501,
            detail=(
                "This Switch deployment has no messaging app of its own to "
                "install. Add a messaging app with your own app's credentials "
                "instead."
            ),
        )
    return service


def _require_tenant_admin(is_admin: bool) -> None:
    if not is_admin:
        raise HTTPException(status_code=403, detail="Workspace admin access required")


def _by_claim(service: MessagingInstallService, platform: str) -> bool:
    return _kind(service, platform) == "claim"


def _kind(
    service: MessagingInstallService, platform: str
) -> Literal["oauth", "claim", "link"]:
    try:
        installer = service.installer(platform)
    except MessagingInstallError as failure:
        raise HTTPException(status_code=404, detail=str(failure)) from failure
    if installer.installs_by_claim:
        return "claim"
    if installer.installs_by_link:
        return "link"
    return "oauth"


@router.get("")
async def installable_platforms(
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> InstallablePlatforms:
    if service is None:
        return InstallablePlatforms(platforms=[], claimable=[], linkable=[])
    oauth = [p for p in service.platforms() if _kind(service, p) == "oauth"]
    # A platform behind a feature flag that is off has no adapter to run what
    # a link would make, so it is not offered.
    linkable = [
        p
        for p in service.platforms()
        if _kind(service, p) == "link" and collab_lifecycle.adapter_class(p) is not None
    ]
    claimable = []
    for platform in service.platforms():
        if not _by_claim(service, platform):
            continue
        connected = await service.platform_connected(session, platform=platform)
        claimable.append(
            ClaimablePlatform(
                platform=platform,
                connected=connected,
                can_add_chat=connected or is_admin,
            )
        )
    return InstallablePlatforms(
        platforms=oauth if is_admin else [],
        claimable=claimable,
        linkable=linkable if is_admin else [],
    )


def _device_links(
    device_links: Mapping[str, DeviceLinks],
    collab_lifecycle: CollaborationBridgeLifecycleService,
    platform: str,
) -> DeviceLinks:
    """The link flow of a platform installed by linking a phone, or 404 for
    one this server does not link that way or does not offer."""
    links = device_links.get(platform)
    if collab_lifecycle.adapter_class(platform) is None or links is None:
        raise HTTPException(
            status_code=404,
            detail=f"This server does not link a phone for {platform}.",
        )
    return links


def _link_target(req: LinkStart) -> LinkTarget:
    if req.own_daemon is not None and req.own_bridge_id is not None:
        raise HTTPException(
            status_code=422,
            detail=(
                "Name a daemon or a connection to link again, not both: a "
                "connection is linked again on the daemon it already uses."
            ),
        )
    if req.own_bridge_id is not None:
        return OwnConnection(bridge_id=req.own_bridge_id)
    if req.own_daemon is not None:
        return OwnDaemon(
            daemon_url=req.own_daemon.daemon_url,
            daemon_secret=(req.own_daemon.daemon_secret or "").strip() or None,
        )
    return None


@router.post("/{platform}/links", status_code=201)
async def begin_link(
    platform: str,
    req: LinkStart,
    device_links: Annotated[Mapping[str, DeviceLinks], Depends(get_device_links)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> LinkStartedBody:
    """Show a code that links the phone holding the account, and wait for it
    in the background.

    Not on the request's session: asking the daemon for a code can take half
    a minute, and the flow commits on both sides of it (the daemon's lease,
    then the flow), so the service opens what it needs."""
    _require_tenant_admin(is_admin)
    links = _device_links(device_links, collab_lifecycle, platform)
    target = _link_target(req)
    try:
        started = await links.start(
            tenant_id=require_tenant_id(), user_id=user.id, target=target
        )
    except LinkBusy as busy:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(busy),
                "reason": busy.reason,
                "retry_after_seconds": busy.retry_after_seconds,
            },
            headers={"Retry-After": str(busy.retry_after_seconds)},
        ) from busy
    except LinkRateLimited as limited:
        raise HTTPException(
            status_code=429,
            detail={
                "message": str(limited),
                "retry_after_seconds": limited.retry_after_seconds,
            },
            headers={"Retry-After": str(limited.retry_after_seconds)},
        ) from limited
    except LinkNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    except LinkRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused
    except LinkUnreachable as unreachable:
        raise HTTPException(status_code=502, detail=str(unreachable)) from unreachable
    logger.info("User %s started %s link %s", user.id, platform, started.id)
    return LinkStartedBody(
        id=started.id,
        status=started.status,
        qr_svg=started.qr_svg,
        expires_at=started.expires_at,
    )


@router.get("/{platform}/links/{link_id}")
async def read_link(
    platform: str,
    link_id: str,
    response: Response,
    device_links: Annotated[Mapping[str, DeviceLinks], Depends(get_device_links)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> LinkStatusBody:
    """Where a link has got to. Read from the database, so any process
    answers, and never cached: it is polled every few seconds."""
    _require_tenant_admin(is_admin)
    links = _device_links(device_links, collab_lifecycle, platform)
    try:
        view = await links.read(tenant_id=require_tenant_id(), flow_id=link_id)
    except LinkNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    response.headers["Cache-Control"] = "no-store"
    return _link_status(view)


@router.delete("/{platform}/links/{link_id}", status_code=204)
async def cancel_link(
    platform: str,
    link_id: str,
    device_links: Annotated[Mapping[str, DeviceLinks], Depends(get_device_links)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> Response:
    """Stop waiting on a link. One that already ended stays as it ended."""
    _require_tenant_admin(is_admin)
    links = _device_links(device_links, collab_lifecycle, platform)
    try:
        await links.cancel(tenant_id=require_tenant_id(), flow_id=link_id)
    except LinkNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    return Response(status_code=204)


def _link_status(view: LinkView) -> LinkStatusBody:
    return LinkStatusBody(
        id=view.id,
        status=view.status,
        expires_at=view.expires_at,
        error=view.error,
        account=(
            None
            if view.account is None
            else LinkedAccountBody(number=view.account.number, aci=view.account.aci)
        ),
        bridge_id=view.bridge_id,
        confirmation=(
            None
            if view.confirmation is None
            else LinkConfirmationBody(
                code=view.confirmation.code, confirmed=view.confirmation.confirmed
            )
        ),
    )


@router.post("/{platform}/claim")
async def begin_claim(
    platform: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> ClaimStart:
    """A link that connects a chat by adding the bot to it, and its code.

    Checked here as well as when the claim is redeemed, so a member told they
    cannot turn the platform on hears it now rather than from the bot. The
    redemption check is the one that holds: whether a connection exists can
    change in the ten minutes between the two.
    """
    installs = _require_installs(service)
    if not _by_claim(installs, platform):
        raise HTTPException(
            status_code=404, detail=f"{platform} is not installed by claiming a chat"
        )
    if not is_admin and not await installs.platform_connected(
        session, platform=platform
    ):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Connecting the first {platform} chat turns {platform} on for "
                "this organisation, which only an admin can do."
            ),
        )
    try:
        link = await installs.begin_claim(session, platform=platform, user_id=user.id)
    except MessagingInstallError as failure:
        # The shared bot has not connected yet, so there is no link to offer.
        raise HTTPException(status_code=503, detail=str(failure)) from failure
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.MESSAGING_INSTALL_STARTED,
        target_type="messaging_install",
        target_id=None,
        details={"platform": platform},
    )
    await session.commit()
    logger.info("Started a %s claim for user %s", platform, user.id)
    return ClaimStart(url=link.url, code=link.code, bot_handle=link.bot_handle)


@router.post("/{platform}/install")
async def begin_install(
    platform: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> InstallStart:
    _require_tenant_admin(is_admin)
    try:
        authorize_url = await _require_installs(service).begin(
            session, platform=platform, user_id=user.id
        )
    except MessagingInstallError as failure:
        raise HTTPException(status_code=404, detail=str(failure)) from failure

    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.MESSAGING_INSTALL_STARTED,
        target_type="messaging_install",
        target_id=None,
        details={"platform": platform},
    )
    await session.commit()
    logger.info("Started a %s install for user %s", platform, user.id)
    return InstallStart(authorize_url=authorize_url)


@router.get("/installs")
async def list_installs(
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> InstalledApps:
    """This organisation's installs, ended ones included.

    An empty list when the deployment registered no app of its own, rather
    than the 501 the install endpoints answer with: a deployment can have
    installs recorded from before its credentials were removed, and a page
    that cannot even show them is worse than one with nothing on it.
    """
    if service is None:
        return InstalledApps(installs=[])
    # A member sees the chats of claim-based platforms, which are rooms, and
    # not the OAuth workspaces, which are an admin's. Only the chats whose room
    # they may read: a private room's chat would otherwise name it to them. An
    # admin sees every chat, to disconnect it, but by its room's name only
    # where they may read the room.
    names = await service.install_names(session)
    rooms = await service.chat_rooms(session)
    principal = caller_principal(user, is_admin)
    readable = await _readable_chats(session, room_store, principal, rooms)
    return InstalledApps(
        installs=[
            _installed(
                install,
                names.get(install.id) if readable(install.id) else None,
                can_disconnect=_disconnect_refusal(
                    service, install.platform, rooms.get(install.id), principal
                )
                is None,
            )
            for install in await service.list_installs(session)
            if is_admin
            or (
                _installs_by_claim_or_gone(service, install.platform)
                and readable(install.id)
            )
        ]
    )


async def _readable_chats(
    session: AsyncSession,
    room_store: RoomStore,
    principal: Principal,
    rooms: dict[str, Room],
) -> Callable[[str], bool]:
    """Whether `principal` may read the room of the chat an install id names:
    open to the workspace, theirs, or one they take part in. An install with
    no room left (an ended chat, or an OAuth install) has none to hide."""
    hidden = {
        room.id
        for room in rooms.values()
        if not room_policy.visible_from_outside(principal, room)
    }
    if hidden and principal.id is not None:
        hidden -= await room_store.involved_room_ids(session, principal.id, hidden)
    return lambda install_id: (
        install_id not in rooms or rooms[install_id].id not in hidden
    )


def _installed(
    install: MessagingInstall, name: str | None, *, can_disconnect: bool
) -> InstalledApp:
    return InstalledApp(
        id=install.id,
        platform=install.platform,
        external_workspace_id=install.external_workspace_id,
        name=name,
        status=install.status,
        scopes=install.scopes,
        bridge_id=install.bridge_id,
        installed_at=install.installed_at,
        ended_at=install.ended_at,
        can_disconnect=can_disconnect,
    )


def _disconnect_refusal(
    service: MessagingInstallService,
    platform: str,
    room: Room | None,
    principal: Principal,
) -> str | None:
    """Why `principal` may not disconnect an install, or None when they may.

    An OAuth install, or a chat whose platform's installer is gone, is the
    tenant's: an admin's. One chat of a claim-based platform is a room, and
    its owner or an admin may disconnect it; once the room is gone, it is the
    tenant's again.
    """
    if not _installs_by_claim_or_gone(service, platform):
        return None if principal.is_admin else "Workspace admin access required"
    if room is None:
        return (
            None
            if principal.is_admin
            else "Only an admin can disconnect a chat whose room is gone."
        )
    # The install is the workspace's to manage, whoever's room the chat is,
    # so an admin may end it too; that shows them nothing in the room.
    if not (room_policy.is_room_owner(principal, room) or principal.is_admin):
        return (
            "Only someone who can change this chat's room in Switch, its owner or "
            "an admin, can disconnect it."
        )
    return None


def _installs_by_claim_or_gone(service: MessagingInstallService, platform: str) -> bool:
    """Whether a platform is claim-based; False once its installer is gone."""
    try:
        return service.installer(platform).installs_by_claim
    except MessagingInstallError:
        return False


@router.delete("/installs/{install_id}")
async def disconnect_install(
    install_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> DisconnectedApp:
    """End an install: revoke the credential, remove the bridge, free the workspace.

    Not on the request's session, deliberately. Disconnecting revokes a token
    at the platform and tears a bridge down, and holding this request's
    transaction open across both would keep a row locked while somebody else's
    API is slow. The service opens what it needs, in the order failure can be
    recovered from. The request's session is used only afterwards, to record
    the disconnect in the audit log.

    **Rooms that used the bridge become internal-only**, which is why this is a
    delete an admin has to ask for rather than anything inferred. One chat
    of a claim-based platform is a room, and whoever may write to that room
    may disconnect it, the same as moving the room onto another bridge.
    """
    installs = _require_installs(service)
    try:
        platform = await installs.install_platform(session, install_id=install_id)
    except MessagingInstallNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    principal = caller_principal(user, is_admin)
    refusal = _disconnect_refusal(
        installs,
        platform,
        (await installs.chat_rooms(session)).get(install_id),
        principal,
    )
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    try:
        disconnected = await installs.disconnect(
            tenant_id=require_tenant_id(), install_id=install_id
        )
    except MessagingInstallNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    except MessagingInstallError as failure:
        # The platform refused to revoke and nothing was destroyed, so this is
        # upstream's answer rather than a fault here — and it is retryable,
        # which the operator needs to be told rather than left to guess.
        raise HTTPException(status_code=502, detail=str(failure)) from failure
    ended = disconnected.install

    await record_audit_event(
        session,
        tenant_id=ended.tenant_id,
        actor_user_id=user.id,
        action=AuditAction.MESSAGING_INSTALL_DISCONNECTED,
        target_type="messaging_install",
        target_id=install_id,
        details={
            "platform": ended.platform,
            "external_workspace_id": ended.external_workspace_id,
        },
    )
    await session.commit()
    logger.info("User %s disconnected messaging install %s", user.id, install_id)
    # Ended, so it has let go of whatever it was called, and a chat has let go
    # of its room (`chat_rooms`), which may leave it an admin's.
    shown = _installed(
        ended,
        None,
        can_disconnect=_disconnect_refusal(installs, ended.platform, None, principal)
        is None,
    )
    return DisconnectedApp(**shown.model_dump(), left_behind=disconnected.left_behind)
