"""What Switch checks about a Zulip server and its bot before connecting.

The same checks back the guided setup (`server_info`, `check_setup`), the
check before a connection is stored (`verify_credentials`) and a running
bridge's version gate, so each refusal is worded once.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.zulip import client as zulip_client
from switch_core.bridges.collaboration.zulip.client import ZulipError, call
from switch_core.bridges.collaboration.zulip.config import (
    GENERIC_BOT,
    MIN_FEATURE_LEVEL,
    MIN_VERSION,
    ZulipConnectionConfig,
    ZulipServerInfo,
    ZulipSetupCheck,
    canonical_origin,
    turn_mode,
)
from switch_core.outbound import (
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
)

#: What every queue Switch registers declares it understands. Zulip refuses a
#: register without `notification_settings_null`; the rest let it send what a
#: current client gets: topic-less "general chat" as an empty topic, archived
#: channels as an update rather than a deletion, and deletions in bulk.
CLIENT_CAPABILITIES = {
    "notification_settings_null": True,
    "empty_topic_name": True,
    "archived_channels": True,
    "bulk_message_deletion": True,
}

_INCOMING_WEBHOOK_BOT = 2
_BOT_KINDS = {
    _INCOMING_WEBHOOK_BOT: "an incoming webhook bot",
    3: "an outgoing webhook bot",
    4: "an embedded bot",
}


def version_refusal(info: ZulipServerInfo) -> str:
    """Why Switch won't connect to an older Zulip."""
    return (
        f"This Zulip runs version {info.zulip_version}, and Switch needs "
        f"Zulip {MIN_VERSION} or newer. Upgrade Zulip, then connect again."
    )


def version_paused(info: ZulipServerInfo) -> str:
    """What a running bridge on an older Zulip says while it waits."""
    return (
        f"Zulip at {info.realm_url} runs version {info.zulip_version}, older "
        f"than {MIN_VERSION}, the oldest Switch works with, so Switch isn't "
        "listening to it. Upgrade Zulip: Switch checks again every 10 minutes "
        "and carries on by itself."
    )


def bot_refusal(me: dict[str, Any]) -> str | None:
    """Why these credentials can't run a bridge, or None when they can: a
    person's account, or a bot of a kind that doesn't hear every message."""
    if not me.get("is_bot"):
        return (
            "These are a person's credentials, not a bot's. Create a Generic "
            "bot under Personal settings, Bots, and use its zuliprc."
        )
    bot_type = me.get("bot_type")
    if bot_type != GENERIC_BOT:
        kind = _BOT_KINDS.get(bot_type if isinstance(bot_type, int) else -1)
        return _not_generic(kind or "not a Generic bot")
    return None


def _not_generic(named: str) -> str:
    return (
        f"This bot is {named}, which hears only some messages. Switch needs "
        "a Generic bot: add one under Personal settings, Bots, with the "
        "type Generic, and use its zuliprc."
    )


def address_refusal(configured: str, realm_url: str) -> str:
    return (
        f"The organization's own address is {realm_url}, not {configured}. "
        "Use the site in the bot's zuliprc, which is that address."
    )


async def server_info(
    server_url: str, *, outbound_policy: OutboundPolicy
) -> ZulipServerInfo:
    """What the Zulip at `server_url` says about itself, before anyone signs
    in. Raises `BridgeCredentialError` with a sentence for the person."""
    try:
        origin = canonical_origin(server_url)
    except ValueError as exc:
        raise BridgeCredentialError(str(exc)) from exc
    async with zulip_client.anonymous_client(origin, outbound_policy) as http:
        settings = await _asked(
            origin, call(http, "GET", "/api/v1/server_settings"), bot=False
        )
    return info_from_settings(origin, settings)


def info_from_settings(origin: str, settings: dict[str, Any]) -> ZulipServerInfo:
    # Zulip before 9.0 names it `realm_uri` only: such a server is still
    # read, to be refused or paused for its version rather than its address.
    realm_url = settings.get("realm_url") or settings.get("realm_uri")
    if not isinstance(realm_url, str) or not realm_url:
        raise BridgeCredentialError(
            f"There's no Zulip organization at {origin}. Use your "
            "organization's own address, the site in the bot's zuliprc."
        )
    try:
        canonical = canonical_origin(realm_url)
    except ValueError as exc:
        raise BridgeCredentialError(
            f"Zulip at {origin} gives its address as {realm_url}, which Switch "
            f"can't connect to: {exc}"
        ) from exc
    feature_level = settings.get("zulip_feature_level")
    level = feature_level if isinstance(feature_level, int) else 0
    return ZulipServerInfo(
        realm_url=canonical,
        realm_name=str(settings.get("realm_name") or ""),
        zulip_version=str(settings.get("zulip_version") or "unknown"),
        feature_level=level,
        supported=level >= MIN_FEATURE_LEVEL,
    )


async def checked_bot(
    config: ZulipConnectionConfig, outbound_policy: OutboundPolicy
) -> tuple[ZulipServerInfo, dict[str, Any]]:
    """The server and the bot behind `config`, once both pass: a supported
    Zulip at the organization's own address, and a Generic bot."""
    info = await server_info(config.server_url, outbound_policy=outbound_policy)
    if not info.supported:
        raise BridgeCredentialError(version_refusal(info))
    if info.realm_url != config.server_url:
        raise BridgeCredentialError(address_refusal(config.server_url, info.realm_url))
    async with zulip_client.api_client(config, outbound_policy) as http:
        me = await _asked(
            config.server_url, call(http, "GET", "/api/v1/users/me"), bot=True
        )
    refusal = bot_refusal(me)
    if refusal is not None:
        raise BridgeCredentialError(refusal)
    return info, me


async def checked_owner(
    config: ZulipConnectionConfig,
    outbound_policy: OutboundPolicy,
    switch_bot: dict[str, Any],
) -> dict[str, Any] | None:
    """The agent bots owner `config` names, once it passes: an active person
    in the organization, not a guest, as Zulip lets only those make bots, and
    the owner of `switch_bot` (the bot `checked_bot` returned) or an admin.

    A bot's owner, and every admin, can read a bot's key and so whatever the
    bot reads. The agents' bots only join channels the Switch bot is in, so
    owned by one of those people they let nobody read more than they could.
    None where `config` names no owner. Run after `checked_bot`, which has
    checked the server."""
    if config.owner_email is None or config.owner_api_key is None:
        return None
    async with zulip_client.account_client(
        config.server_url, config.owner_email, config.owner_api_key, outbound_policy
    ) as http:
        try:
            me = await _asked(
                config.server_url, call(http, "GET", "/api/v1/users/me"), bot=True
            )
        except BridgeCredentialError as exc:
            if not isinstance(exc.__cause__, ZulipError):
                raise
            raise BridgeCredentialError(owner_refused(exc.__cause__)) from exc.__cause__
    refusal = owner_refusal(me, switch_bot)
    if refusal is not None:
        raise BridgeCredentialError(refusal)
    return me


def owner_refusal(me: dict[str, Any], switch_bot: dict[str, Any]) -> str | None:
    """Why the account `me` may not own the agents' bots beside `switch_bot`,
    both as `GET /users/me` gives them, or None where it may."""
    if me.get("is_bot"):
        return OWNER_IS_A_BOT
    if me.get("role") == _GUEST_ROLE:
        return OWNER_IS_A_GUEST
    if me.get("user_id") != switch_bot.get("bot_owner_id") and me.get("role") not in (
        _ORG_OWNER_ROLE,
        _ADMIN_ROLE,
    ):
        return OWNER_NOT_ALLOWED
    return None


def owner_refused(exc: ZulipError) -> str:
    """Why Zulip refused the agent bots owner's email and key, for the person."""
    code = zulip_client.refusal_code(exc)
    if code == "INVALID_API_KEY":
        return OWNER_WRONG_KEY
    if code == "USER_DEACTIVATED":
        return (
            "The agent bots owner's account is deactivated in Zulip. Use the "
            "account of someone active in the organization."
        )
    return (
        f"Zulip refused the agent bots owner's email and API key: {exc.msg}. "
        f"{_OWNER_KEY_WHERE}"
    )


async def check_setup(
    connection_config: dict[str, object], *, outbound_policy: OutboundPolicy
) -> ZulipSetupCheck:
    """Check a bot's credentials and say whose bot it is and how turns will
    show. Stores nothing, and leaves no event queue behind."""
    try:
        config = ZulipConnectionConfig.model_validate(connection_config)
    except ValueError as exc:
        raise BridgeCredentialError(_first_error(exc)) from exc
    info, me = await checked_bot(config, outbound_policy)
    agent_bots_owner = await checked_owner(config, outbound_policy, me)
    async with zulip_client.api_client(config, outbound_policy) as http:
        owner_name: str | None = None
        owner_id = me.get("bot_owner_id")
        if isinstance(owner_id, int):
            owner = await _asked(
                config.server_url,
                call(http, "GET", f"/api/v1/users/{owner_id}"),
                bot=True,
            )
            owner_name = str(owner["user"]["full_name"])
        registered = await _asked(
            config.server_url,
            call(
                http,
                "POST",
                "/api/v1/register",
                data={
                    "event_types": json.dumps(["realm"]),
                    "fetch_event_types": json.dumps(["realm"]),
                    "client_capabilities": json.dumps(CLIENT_CAPABILITIES),
                },
            ),
            bot=True,
        )
        queue_id = registered.get("queue_id")
        if isinstance(queue_id, str):
            await _asked(
                config.server_url,
                call(http, "DELETE", "/api/v1/events", params={"queue_id": queue_id}),
                bot=True,
            )
    return ZulipSetupCheck(
        server=info,
        bot_full_name=str(me.get("full_name") or ""),
        bot_email=str(me.get("email") or config.bot_email),
        owner_name=owner_name,
        agent_bots_owner_name=(
            str(agent_bots_owner.get("full_name") or "")
            if agent_bots_owner is not None
            else None
        ),
        turn_mode=turn_mode(
            editing_allowed=bool(registered.get("realm_allow_message_editing", True)),
            edit_limit_seconds=_seconds_or_none(
                registered.get("realm_message_content_edit_limit_seconds")
            ),
        ),
    )


def _seconds_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _first_error(exc: ValueError) -> str:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        found = errors()
        if found:
            message = str(found[0].get("msg", exc))
            return message.removeprefix("Value error, ")
    return str(exc)


WRONG_KEY = (
    "Zulip doesn't accept that bot email and API key together. Copy both "
    "again from the bot's zuliprc, under Personal settings, Bots."
)

_ORG_OWNER_ROLE = 100
_ADMIN_ROLE = 200
_GUEST_ROLE = 600
_OWNER_KEY_WHERE = (
    "Copy both again from the account's zuliprc, under Personal settings, "
    "Account & privacy, API key."
)
OWNER_WRONG_KEY = (
    "Zulip doesn't accept that owner email and API key together. " + _OWNER_KEY_WHERE
)
OWNER_IS_A_BOT = (
    "The agent bots owner must be a person's account, not a bot's: Zulip "
    "lets only people make bots."
)
OWNER_NOT_ALLOWED = (
    "The agent bots owner must be the person who owns the Switch bot, or an "
    "admin of the Zulip organization: the agents' bots join the channels the "
    "Switch bot is in, and a bot's owner can read whatever it reads. Use the "
    "zuliprc of the Switch bot's owner or of an admin."
)
OWNER_IS_A_GUEST = (
    "The agent bots owner is a guest in Zulip, and guests can't make bots. "
    "Use a member's account."
)

BOT_DEACTIVATED = (
    "This bot is deactivated in Zulip, so it can't connect. A Zulip admin can "
    "reactivate it under Organization settings, Bots; reactivating a bot whose "
    "owner is gone gives it a new key, so copy its zuliprc again afterwards."
)


async def _asked(server_url: str, request: Any, *, bot: bool) -> dict[str, Any]:
    """Await one call, with what went wrong as a sentence for the person."""
    try:
        answer: dict[str, Any] = await request
    except OutboundHostUnresolved as exc:
        raise BridgeCredentialError(
            f"Could not reach Zulip at {server_url}: {exc}. Check the address: "
            "it's the site in the bot's zuliprc."
        ) from exc
    except OutboundURLRefused as exc:
        raise BridgeCredentialError(
            f"Switch may not connect to Zulip at {server_url}: {exc}"
        ) from exc
    except httpx.HTTPError as exc:
        raise BridgeCredentialError(
            f"Could not reach Zulip at {server_url}: {exc}"
        ) from exc
    except ZulipError as exc:
        if exc.code == "NOT_JSON" and not bot:
            raise BridgeCredentialError(
                f"{server_url} doesn't answer as a Zulip server does. Check the "
                "address: it's the site in the bot's zuliprc."
            ) from exc
        if not bot:
            raise BridgeCredentialError(
                f"Zulip at {server_url} answered: {exc.msg}. Check the address: "
                "it's the site in the bot's zuliprc."
            ) from exc
        code = zulip_client.refusal_code(exc)
        if code == "INVALID_API_KEY":
            raise BridgeCredentialError(WRONG_KEY) from exc
        if code == "USER_DEACTIVATED":
            raise BridgeCredentialError(BOT_DEACTIVATED) from exc
        if code == "INCOMING_WEBHOOK_BOT":
            raise BridgeCredentialError(
                _not_generic(_BOT_KINDS[_INCOMING_WEBHOOK_BOT])
            ) from exc
        server = zulip_client.server_attention(exc, server_url)
        if server is not None:
            raise BridgeCredentialError(server) from exc
        if code in zulip_client.DEAD_BOT_CODES:
            raise BridgeCredentialError(
                f"Zulip refused the bot's email and API key: {exc.msg}. Copy "
                "both again from the bot's zuliprc, under Personal settings, Bots."
            ) from exc
        raise BridgeCredentialError(f"Zulip refused the bot: {exc.msg}") from exc
    return answer
