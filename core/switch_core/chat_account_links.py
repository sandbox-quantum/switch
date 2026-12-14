"""What a chat account can do about its own links to Switch users, from the
account itself: confirm one with a code (CHOO-3881), list them, or drop one.

The bridge that hears these commands answers them itself, without a room
(CHOO-4121): none of them is about a room, and a person linking an account
they have only just made may not be in any channel Switch is in. The in-room
handlers in `bridges/agent/commands.py` call the same functions, for a command
typed somewhere else.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import CollaborationBridge, ExternalUser
from switch_core.db.stores.external_user_store import (
    CodeNotAccepted,
    ExternalUserStore,
    NoSuchLink,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.telemetry.attribution import chat_account_key
from switch_core.telemetry.people import as_person, hours_since
from switch_core.telemetry.service import TelemetryService, emit_after_commit
from switch_core.telemetry.snapshot import normalise_platform

if TYPE_CHECKING:
    from switch_core.room_service import RoomService

logger = logging.getLogger(__name__)

# Answered by the bridge that heard them, never relayed into a room.
ACCOUNT_COMMANDS = frozenset({"link-account", "unlink-account"})

LINK_USAGE = (
    "Usage: `link-account CODE`, with the code Switch showed you when you "
    "linked this account."
)
CODE_REFUSED = (
    "⚠️ That code doesn't match a link waiting for this account, or it has "
    "expired. Get a new code in Switch, and post it from the account you're "
    "linking."
)
NOT_LINKED = "This account isn't linked to any Switch user."

# The dashboard page a person links their chat accounts on.
MESSAGING_APPS_PATH = "/settings/messaging-apps"

_warned_no_dashboard = False


def way_back_to_switch(
    dashboard_base_url: str | None, linked_bridge_id: str | None
) -> str | None:
    """The line that points a chat account's holder back to where they link
    accounts in Switch, for the end of a message about a link.

    Most people start a link in a browser and come here to tap a number, so
    the message says where to go back to. After a link is confirmed,
    `linked_bridge_id` names the app it was in, and the page opens on saying
    so, as it does for someone who waited there. None on a server with no
    dashboard address, where there is nowhere true to point: said once in the
    log rather than guessed at.
    """
    global _warned_no_dashboard
    if dashboard_base_url is None:
        if not _warned_no_dashboard:
            _warned_no_dashboard = True
            logger.warning(
                "Messages about linking a chat account carry no link back to "
                "Switch: the server has no dashboard address. Set "
                "FRONTEND_BASE_URL, or GATEWAY_PUBLIC_URL where switch-core "
                "serves the dashboard."
            )
        return None
    page = f"{dashboard_base_url.rstrip('/')}{MESSAGING_APPS_PATH}"
    if linked_bridge_id is not None:
        page = f"{page}?{urlencode({'linked': linked_bridge_id})}"
    return f"Back to Switch: {page}"


def with_way_back(text: str, way_back: str | None) -> str:
    return text if way_back is None else f"{text}\n\n{way_back}"


#: How to unlink the Switch user a confirmation names, as the rest of "If
#: that isn't you, …": given their name and the connection's stored config.
UnlinkInstructions = Callable[[str, Mapping[str, object]], str]


def unlink_the_way_you_ran_this(name: str, _config: Mapping[str, object]) -> str:
    """For a link confirmed with a command. "The way you ran this" because
    platforms differ in how a command reaches Switch: typed with `!`, as a
    slash command, or with the app mentioned, and the person just did one."""
    return f"run `unlink-account {name}` the way you ran this command"


def linked_notice(platform: str, username: str, name: str, *, unlink: str) -> str:
    """What the account is told once a link is confirmed.

    Names the Switch user, so whoever confirmed it sees who the account is now
    recognised as, and how to take that back if it is not them: `unlink`
    finishes "If that isn't you, …".
    """
    return (
        f"✅ Linked this {platform} account ({username}) to Switch user "
        f"**{name}**. If that isn't you, {unlink}."
    )


async def confirm_with_code(
    session: AsyncSession,
    *,
    external_user_store: ExternalUserStore,
    user_store: UserStore,
    account: ExternalUser,
    account_name: str,
    code: str,
    only_here: bool,
    telemetry: TelemetryService | None,
) -> str | None:
    """Confirm the link `code` was issued for, from the account that posted
    it, and say what happened.

    `only_here` says the command reached this server alone: a slash command,
    a button, or a direct conversation with this app. A code typed in a
    channel can reach the apps of several Switch servers sharing a workspace,
    and only the one it was issued on should answer: a server with no link
    waiting for the account says nothing (None) rather than contradicting the
    one that linked it. A wrong or expired code still gets an answer from the
    server waiting for one.

    Only the Switch user was shown the code, and the platform says which
    account posted it, so a match proves one person holds both. A code posted
    from any other account matches nothing, which is why posting it in a busy
    channel gives nothing away.

    `account_name` is how the confirmation names the account: its handle,
    or the person's name where the platform gave them none.

    The caller replies after closing `session`: a rejected code may have
    locked the request it was checked against, and nobody should wait on that
    while a reply is written.
    """
    try:
        request = await external_user_store.redeem_link_code(
            session, account, code, user_store
        )
    except CodeNotAccepted:
        if only_here or await external_user_store.has_link_request(session, account):
            return CODE_REFUSED
        return None
    return await record_confirmed_link(
        session,
        user_store=user_store,
        account=account,
        account_name=account_name,
        user_id=request.user_id,
        by="code",
        telemetry=telemetry,
        unlink_instructions=unlink_the_way_you_ran_this,
    )


async def record_confirmed_link(
    session: AsyncSession,
    *,
    user_store: UserStore,
    account: ExternalUser,
    account_name: str,
    user_id: str,
    by: Literal["code", "prompt"],
    unlink_instructions: UnlinkInstructions,
    telemetry: TelemetryService | None,
) -> str:
    """Audit a link `account` has just confirmed to `user_id`, commit, and say
    what to tell the account.

    The one place a confirmation is recorded, whichever proof the account
    gave: a code it posted (`by="code"`) or a number it tapped
    (`by="prompt"`). A tapped number had no command to point back at, so its
    `unlink_instructions` give the platform's own command and where it works.
    """
    linked = await user_store.get(session, user_id)
    bridge = await session.get(CollaborationBridge, account.bridge_id)
    # Both are held by foreign keys from the rows just written.
    if linked is None or bridge is None:
        raise RuntimeError(
            f"Confirmed a link for user {user_id} on bridge "
            f"{account.bridge_id}, but could not read either back"
        )
    name, platform = linked.name, bridge.display_name
    await record_audit_event(
        session,
        tenant_id=account.tenant_id,
        actor_user_id=user_id,
        action=AuditAction.BRIDGE_IDENTITY_CLAIMED,
        target_type="external_user",
        target_id=account.id,
        details={"bridge_id": account.bridge_id, "user_id": user_id, "by": by},
    )
    # Both ids together, so Amplitude merges what the chat account did before
    # it was linked into the person's account.
    with as_person(
        user_id,
        on_behalf=False,
        chat_account=chat_account_key(account.bridge_id, account.external_user_id),
    ):
        emit_after_commit(
            session,
            telemetry,
            "chat_account_linked",
            {
                "bridge_platform": normalise_platform(bridge.type),
                "method": by,
                "hours_since_first_seen": hours_since(account.created_at),
            },
        )
    await session.commit()
    return linked_notice(
        platform,
        account_name,
        name,
        unlink=unlink_instructions(name, bridge.connection_config or {}),
    )


def strip_quotes(text: str) -> str:
    text = text.strip()
    for opening, closing in (('"', '"'), ("'", "'"), ("\u201c", "\u201d")):
        if len(text) >= 2 and text.startswith(opening) and text.endswith(closing):
            return text[1:-1].strip()
    return text


async def unlink_account(
    session: AsyncSession,
    *,
    external_user_store: ExternalUserStore,
    user_store: UserStore,
    room_service: RoomService,
    account: ExternalUser,
    wanted: str,
    only_here: bool,
) -> str | None:
    """List the Switch users this account is linked to, or remove the one
    `wanted` names, and say what happened. Their chat with their switch-buddy
    from this account stops reaching their buddy's room as the link goes
    (`RoomService.unbridge_buddy_chats`).

    Says nothing (None) when the account has no links here and the command
    may have reached other Switch servers too (`only_here`, as for
    `confirm_with_code`): one of them may have the link.

    The account's own say over its links, for someone who has no Switch login
    to fix one with: a link confirmed by mistake, or one made before links
    needed confirming. It only ever touches `account`.
    """
    wanted = strip_quotes(wanted)
    claims = (await external_user_store.claims_for(session, [account.id])).get(
        account.id, []
    )
    users = {
        user.id: user
        for user in await user_store.get_many(session, [c.user_id for c in claims])
    }
    linked = sorted(
        (
            (users[c.user_id].name, users[c.user_id].email, c)
            for c in claims
            if c.user_id in users
        ),
        key=lambda entry: entry[0].casefold(),
    )
    listing = "\n".join(
        f"- **{name}**"
        + (
            ""
            if claim.verified_at is not None
            else " (made before links needed confirming)"
        )
        for name, _email, claim in linked
    )

    if not linked and not only_here:
        return None
    if not wanted:
        if not linked:
            return NOT_LINKED
        return (
            f"This account is linked to:\n{listing}\n\nRun "
            "`unlink-account NAME` the way you ran this command to remove one."
        )

    needle = wanted.casefold()
    matches = [
        claim
        for name, email, claim in linked
        if needle in (name.casefold(), email.casefold())
    ]
    if not matches:
        return f"⚠️ This account isn't linked to a Switch user called **{wanted}**." + (
            f" It is linked to:\n{listing}" if linked else ""
        )
    if len(matches) > 1:
        return (
            f"⚠️ More than one Switch user linked to this account goes by "
            f"**{wanted}**. Run `unlink-account` with their email instead."
        )
    user_id = matches[0].user_id
    name = users[user_id].name
    try:
        await external_user_store.release(session, account, user_id)
    except NoSuchLink:
        # Unlinked some other way while this ran: the outcome asked for.
        return f"This account is no longer linked to Switch user **{name}**."
    unbridged = await room_service.unbridge_buddy_chats(session, account, user_id)
    await record_audit_event(
        session,
        tenant_id=account.tenant_id,
        actor_user_id=None,
        action=AuditAction.BRIDGE_IDENTITY_RELEASED,
        target_type="external_user",
        target_id=account.id,
        details={
            "bridge_id": account.bridge_id,
            "user_id": user_id,
            "by": "chat_account",
        },
    )
    await session.commit()
    room_service.buddy_chats_unbridged(account.bridge_id, unbridged)
    return f"Unlinked this account from Switch user **{name}**."
