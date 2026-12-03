"""Starting an install: the authenticated leg, and the only one that picks a tenant.

The endpoint answers with a URL rather than a redirect. The install has to
begin in a top-level browser window on the platform's own domain, and a
redirect from an XHR the operator's dashboard made would be followed by the
XHR, not by the window. Handing the URL back and letting the page navigate is
the shape that works.

**Where the browser comes back to is decided here too.** A dashboard page
starting an install names itself (`return_to`, a path), and the callback sends
the browser back to that path on the dashboard's origin when it is done. The
origin is the request's `Origin`, accepted only when it is one of the server's
own (`origin_check.own_origin`), so nobody can start an install that ends on
someone else's site. Switch Console names no page: it opens the system
browser, and there is nothing to return to.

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
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import room_policy
from switch_core.authz import Action, Principal, can
from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import MessagingInstallService
from switch_core.config import SwitchConfig
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import MessagingInstall, Room, User, require_tenant_id
from switch_core.db.stores.messaging_install_store import (
    MessagingInstallNotFound,
)
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import (
    get_config,
    get_install_service,
    get_session,
)
from switch_core.gateway.origin_check import allowed_origins, own_origin

logger = logging.getLogger(__name__)

router = APIRouter()

#: The longest dashboard path an install may return to.
_RETURN_TO_MAX = 2048


class InstallRequest(BaseModel):
    """Where on the dashboard the callback sends the browser back to."""

    return_to: str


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
    # its id.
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


def _return_url(request: Request, config: SwitchConfig, return_to: str) -> str:
    """The absolute dashboard URL for `return_to`, or a 400 saying why not.

    A path and nothing else: one leading slash, so it cannot name another host
    (`//host`) or carry a scheme, no backslash, which browsers read as a slash,
    and no control characters. Put on the request's own origin, and only one
    of the server's own, which is what keeps the callback's redirect from
    being an open one.
    """
    if (
        not return_to.startswith("/")
        or return_to.startswith("//")
        or "\\" in return_to
        or len(return_to) > _RETURN_TO_MAX
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in return_to)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "return_to must be a path on the dashboard: starting with a "
                f"single '/', at most {_RETURN_TO_MAX} characters, with no "
                "backslash or control characters."
            ),
        )
    origin = own_origin(
        request.headers.get("origin"),
        allowed_origins(config),
        request.headers.get("host"),
    )
    if origin is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "return_to needs the request's Origin to be one of this Switch "
                "server's own origins, and it is missing or is not one."
            ),
        )
    return f"{origin}{return_to}"


def _require_tenant_admin(is_admin: bool) -> None:
    if not is_admin:
        raise HTTPException(status_code=403, detail="Workspace admin access required")


def _by_claim(service: MessagingInstallService, platform: str) -> bool:
    try:
        return service.installer(platform).installs_by_claim
    except MessagingInstallError as failure:
        raise HTTPException(status_code=404, detail=str(failure)) from failure


@router.get("")
async def installable_platforms(
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> InstallablePlatforms:
    if service is None:
        return InstallablePlatforms(platforms=[], claimable=[])
    oauth = [p for p in service.platforms() if not _by_claim(service, p)]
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
        platforms=oauth if is_admin else [], claimable=claimable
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
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[MessagingInstallService | None, Depends(get_install_service)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    # Absent from Switch Console, which has no page to return to.
    body: Annotated[InstallRequest | None, Body()] = None,
) -> InstallStart:
    _require_tenant_admin(is_admin)
    return_url = None if body is None else _return_url(request, config, body.return_to)
    try:
        authorize_url = await _require_installs(service).begin(
            session, platform=platform, user_id=user.id, return_to=return_url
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
    # they may read: a private room's chat would otherwise name it to them.
    names = await service.install_names(session)
    rooms = await service.chat_rooms(session)
    principal = Principal(user.id, is_admin)
    return InstalledApps(
        installs=[
            _installed(
                install,
                names.get(install.id),
                can_disconnect=_disconnect_refusal(
                    service, install.platform, rooms.get(install.id), principal
                )
                is None,
            )
            for install in await service.list_installs(session)
            if is_admin
            or (
                _installs_by_claim_or_gone(service, install.platform)
                and _room_allows(principal, "read", rooms.get(install.id))
            )
        ]
    )


def _room_allows(principal: Principal, action: Action, room: Room | None) -> bool:
    """Whether a chat's room lets `principal` act on it; a chat with no room
    left (an ended one) has nothing private to show."""
    if action == "read":
        return room is None or room_policy.visible_from_outside(principal, room)
    return room is None or can(principal, action, room)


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
    if not room_policy.is_room_owner(principal, room):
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
) -> InstalledApp:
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
    principal = Principal(user.id, is_admin)
    refusal = _disconnect_refusal(
        installs,
        platform,
        (await installs.chat_rooms(session)).get(install_id),
        principal,
    )
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    try:
        ended = await installs.disconnect(
            tenant_id=require_tenant_id(), install_id=install_id
        )
    except MessagingInstallNotFound as missing:
        raise HTTPException(status_code=404, detail=str(missing)) from missing
    except MessagingInstallError as failure:
        # The platform refused to revoke and nothing was destroyed, so this is
        # upstream's answer rather than a fault here — and it is retryable,
        # which the operator needs to be told rather than left to guess.
        raise HTTPException(status_code=502, detail=str(failure)) from failure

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
    return _installed(
        ended,
        None,
        can_disconnect=_disconnect_refusal(installs, ended.platform, None, principal)
        is None,
    )
