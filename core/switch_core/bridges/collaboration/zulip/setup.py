"""What Switch checks about a Zulip server and its bot before connecting.

The same checks back the guided setup (`server_info`, `check_setup`), the
check before a connection is stored (`verify_credentials`) and a running
bridge's version gate, so each refusal is worded once.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from switch_core.bridges.collaboration.adapter import ProvisionedConfig
from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.zulip import client as zulip_client
from switch_core.bridges.collaboration.zulip.agent_bots import is_agent_bot_email
from switch_core.bridges.collaboration.zulip.client import ZulipError, call
from switch_core.bridges.collaboration.zulip.config import (
    GENERIC_BOT,
    MADE_BOT_ID,
    MIN_FEATURE_LEVEL,
    MIN_VERSION,
    NAME_LIMIT,
    NEW_BOT_NAME,
    TurnMode,
    ZulipAccountCheck,
    ZulipConnectionConfig,
    ZulipNewBot,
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

logger = logging.getLogger(__name__)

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
        f"Use {realm_url}."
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
            f"There's no Zulip organization at {origin}. Use the address you "
            "open your organization at."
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
        mode = await _turn_mode(config.server_url, http)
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
        turn_mode=mode,
    )


async def _turn_mode(server_url: str, http: httpx.AsyncClient) -> TurnMode:
    """The turn mode the organization's edit settings give, read through a
    queue registered for the realm alone and deleted straight after."""
    registered = await _asked(
        server_url,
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
            server_url,
            call(http, "DELETE", "/api/v1/events", params={"queue_id": queue_id}),
            bot=True,
        )
    return turn_mode(
        editing_allowed=bool(registered.get("realm_allow_message_editing", True)),
        edit_limit_seconds=_seconds_or_none(
            registered.get("realm_message_content_edit_limit_seconds")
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
        logger.warning("Zulip at %s did not resolve: %s", server_url, exc)
        raise BridgeCredentialError(
            f"Could not reach Zulip at {server_url}: its name doesn't resolve. "
            "Check the address: it's the one you open Zulip at."
        ) from exc
    except OutboundURLRefused as exc:
        # The refusal names the address the host resolved to, which is the
        # operator's to read, not the person's: it maps the network Switch runs in.
        logger.warning("Switch may not connect to Zulip at %s: %s", server_url, exc)
        raise BridgeCredentialError(
            f"Switch may not connect to Zulip at {server_url}: it isn't a public "
            "address, or not one Switch connects to. An operator can allow a "
            "private one with OUTBOUND_ALLOWED_PRIVATE_HOSTS."
        ) from exc
    except httpx.HTTPError as exc:
        raise BridgeCredentialError(
            f"Could not reach Zulip at {server_url}: {exc}"
        ) from exc
    except ZulipError as exc:
        if exc.code == "NOT_JSON" and not bot:
            raise BridgeCredentialError(
                f"{server_url} doesn't answer as a Zulip server does. Check the "
                "address: it's the one you open Zulip at."
            ) from exc
        if not bot:
            raise BridgeCredentialError(
                f"Zulip at {server_url} answered: {exc.msg}. Check the address: "
                "it's the one you open Zulip at."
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


# ── Switch making the bot ────────────────────────────────────────────────────

_ACCOUNT_KEY_WHERE = (
    "Download your zuliprc again, under Personal settings, Account & privacy, API key."
)
ACCOUNT_WRONG_KEY = (
    "Zulip doesn't accept that email and API key together. " + _ACCOUNT_KEY_WHERE
)
ACCOUNT_IS_A_BOT = (
    "This is a bot's zuliprc. Give the zuliprc of your own account, from "
    "Personal settings, Account & privacy, or connect the bot as one you made."
)
ACCOUNT_IS_A_GUEST = (
    "You're a guest in this Zulip organization, and guests can't make bots. "
    "Ask a member or an admin to connect Switch."
)
ACCOUNT_DEACTIVATED = (
    "This account is deactivated in Zulip. Use the zuliprc of someone active "
    "in the organization."
)
BOT_AND_NEW_BOT = (
    "Give either a name for the bot Switch makes or the email and key of a bot "
    "you made, not both."
)
NEW_BOT_NEEDS_ACCOUNT = (
    "Switch makes the bot with your own Zulip account: give your account's "
    "email and API key, from your zuliprc, with the bot's name."
)
MADE_BOT_SET = "Switch records which bot it made for a connection; it can't be set."

#: What Zulip answers a bot whose address is taken, by any account,
#: deactivated ones too (`EmailAlreadyInUseError`).
_ADDRESS_TAKEN = "Email is already in use."
#: How many addresses Switch tries for a bot it makes, `<name>-bot@…`, then
#: `<name>-2-bot@…` and on: a deactivated bot keeps its address.
ADDRESS_TRIES = 10
#: The longest a short name is made from the bot's name.
_SHORT_NAME_LIMIT = 40
#: The picture a bot Switch makes is given: Switch's own.
_PICTURE = Path(__file__).parent / "switch-bot.png"


@dataclass(frozen=True)
class MadeBot:
    """A Generic bot Switch made with a person's account."""

    user_id: int
    email: str
    api_key: str


def bot_short_name(name: str, attempt: int) -> str:
    """The short name, from which Zulip makes the bot's address, of the
    `attempt`th try (from 0) at making a bot named `name`: the name in
    lowercase letters, digits and dashes, or `switch` where none are left or
    it would read as an agent's bot."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:_SHORT_NAME_LIMIT]
    slug = slug.strip("-")
    if not slug or is_agent_bot_email(f"{slug}-bot@x"):
        slug = "switch"
    return slug if attempt == 0 else f"{slug}-{attempt + 1}"


def account_refusal(me: dict[str, Any]) -> str | None:
    """Why the account `me` (`GET /users/me`) can't make the Switch bot, or
    None: Zulip lets only people who aren't guests make bots."""
    if me.get("is_bot"):
        return ACCOUNT_IS_A_BOT
    if me.get("role") == _GUEST_ROLE:
        return ACCOUNT_IS_A_GUEST
    return None


def _account_refused(exc: ZulipError) -> str:
    code = zulip_client.refusal_code(exc)
    if code == "INVALID_API_KEY":
        return ACCOUNT_WRONG_KEY
    if code == "USER_DEACTIVATED":
        return ACCOUNT_DEACTIVATED
    return f"Zulip refused your email and API key: {exc.msg}. {_ACCOUNT_KEY_WHERE}"


async def _account_asked(server_url: str, request: Any) -> dict[str, Any]:
    """`_asked` for a call with a person's account, its refusals said about
    that account rather than a bot."""
    try:
        return await _asked(server_url, request, bot=True)
    except BridgeCredentialError as exc:
        cause = exc.__cause__
        if not isinstance(cause, ZulipError) or zulip_client.refusal_code(
            cause
        ) not in ("INVALID_API_KEY", "USER_DEACTIVATED"):
            raise
        raise BridgeCredentialError(_account_refused(cause)) from cause


async def _supported_server(
    server_url: str, outbound_policy: OutboundPolicy
) -> ZulipServerInfo:
    info = await server_info(server_url, outbound_policy=outbound_policy)
    if not info.supported:
        raise BridgeCredentialError(version_refusal(info))
    if info.realm_url != server_url:
        raise BridgeCredentialError(address_refusal(server_url, info.realm_url))
    return info


async def check_account(
    server_url: str, email: str, api_key: str, *, outbound_policy: OutboundPolicy
) -> ZulipAccountCheck:
    """A person's account, from their zuliprc, checked as one Switch can make
    the bot with, and the turn mode the organization gives. Stores nothing,
    and leaves no event queue behind."""
    try:
        new = ZulipNewBot.model_validate(
            {
                "server_url": server_url,
                "owner_email": email,
                "owner_api_key": api_key,
                NEW_BOT_NAME: "Switch",
            }
        )
    except ValidationError as exc:
        raise BridgeCredentialError(_first_error(exc)) from exc
    info = await _supported_server(new.server_url, outbound_policy)
    async with zulip_client.account_client(
        new.server_url, new.owner_email, new.owner_api_key, outbound_policy
    ) as http:
        me = await _account_asked(new.server_url, call(http, "GET", "/api/v1/users/me"))
        refusal = account_refusal(me)
        if refusal is not None:
            raise BridgeCredentialError(refusal)
        mode = await _turn_mode(new.server_url, http)
    return ZulipAccountCheck(
        server=info, full_name=str(me.get("full_name") or ""), turn_mode=mode
    )


def _not_made(exc: ZulipError, name: str, realm: ZulipServerInfo) -> str:
    """Why Zulip didn't make the bot named `name`, for the person."""
    if exc.msg == "Name is already in use.":
        return (
            f'Zulip already has an account named "{name}". Give the bot another name.'
        )
    if exc.msg == "Unique names required in this organization.":
        return (
            f"{realm.realm_name} needs every name to be unique, and an account "
            f'there, perhaps a deactivated one, is already named "{name}". Give '
            "the bot another name."
        )
    if exc.msg == "Insufficient permission":
        return (
            f"Zulip doesn't let your account make bots in {realm.realm_name}: an "
            "admin decides who can, under Organization settings, Permissions. "
            "Ask an admin to connect Switch, or to make a Generic bot you can "
            "connect instead."
        )
    return f"Zulip didn't make the bot: {exc.msg}"


async def make_bot(new: ZulipNewBot, *, outbound_policy: OutboundPolicy) -> MadeBot:
    """Make a Generic bot named `new.new_bot_name`, owned by the account
    `new` names, at the first free address, with Switch's picture.

    Raises `BridgeCredentialError` with a sentence for the person where
    Zulip makes none. A bot made and then not read back is taken back."""
    realm = await _supported_server(new.server_url, outbound_policy)
    async with zulip_client.account_client(
        new.server_url, new.owner_email, new.owner_api_key, outbound_policy
    ) as http:
        me = await _account_asked(new.server_url, call(http, "GET", "/api/v1/users/me"))
        refusal = account_refusal(me)
        if refusal is not None:
            raise BridgeCredentialError(refusal)
        made: dict[str, Any] | None = None
        for attempt in range(ADDRESS_TRIES):
            try:
                made = await _account_asked(
                    new.server_url,
                    call(
                        http,
                        "POST",
                        "/api/v1/bots",
                        data={
                            "full_name": new.new_bot_name,
                            "short_name": bot_short_name(new.new_bot_name, attempt),
                            "bot_type": str(GENERIC_BOT),
                        },
                    ),
                )
            except BridgeCredentialError as exc:
                cause = exc.__cause__
                if not isinstance(cause, ZulipError):
                    raise
                if cause.msg == _ADDRESS_TAKEN:
                    continue
                raise BridgeCredentialError(
                    _not_made(cause, new.new_bot_name, realm)
                ) from cause
            break
        if made is None:
            raise BridgeCredentialError(
                f"Zulip already has accounts at every address Switch tried for "
                f'a bot named "{new.new_bot_name}". Give the bot another name.'
            )
        user_id = int(made["user_id"])
        try:
            found = await _account_asked(
                new.server_url, call(http, "GET", f"/api/v1/users/{user_id}")
            )
            bot = MadeBot(
                user_id=user_id,
                email=str(found["user"]["email"]),
                api_key=str(made["api_key"]),
            )
            await _give_picture(new.server_url, http, bot)
        except BaseException:
            try:
                await unmake_bot(new, user_id, outbound_policy=outbound_policy)
            except Exception:
                logger.exception(
                    "Zulip bot %s, made for a new connection and not read back, "
                    "could not be taken back; it is left active",
                    user_id,
                )
            raise
    logger.info(
        "Made Zulip bot %s (user %s) for a new connection to %s",
        new.new_bot_name,
        bot.user_id,
        new.server_url,
    )
    return bot


async def _give_picture(server_url: str, http: httpx.AsyncClient, bot: MadeBot) -> None:
    """Switch's picture for the bot. A bot works without one, so a refusal
    is logged rather than raised, and the bot keeps Zulip's own."""
    try:
        await call(
            http,
            "PATCH",
            f"/api/v1/bots/{bot.user_id}",
            files={"file": ("switch.png", _PICTURE.read_bytes(), "image/png")},
        )
    except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
        logger.warning(
            "Zulip at %s didn't take Switch's picture for bot %s, which keeps "
            "Zulip's own: %s",
            server_url,
            bot.user_id,
            exc,
        )


async def deactivate_bot(
    owner: httpx.AsyncClient, user_id: int, *, renamed_from: str | None
) -> None:
    """Deactivate a bot through its owner's account. Given its name, it is
    renamed out of the way first, so an organization that requires unique
    names doesn't keep that name from the next bot; a rename refused is
    logged, and the bot is deactivated all the same."""
    if renamed_from is not None:
        unused = f"{renamed_from[: NAME_LIMIT - 20]} (unused {user_id})"
        try:
            await call(
                owner, "PATCH", f"/api/v1/bots/{user_id}", data={"full_name": unused}
            )
        except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
            logger.warning(
                "Could not rename Zulip bot %s before deactivating it: %s",
                user_id,
                exc,
            )
    await call(owner, "DELETE", f"/api/v1/bots/{user_id}")


async def unmake_bot(
    new: ZulipNewBot, user_id: int, *, outbound_policy: OutboundPolicy
) -> None:
    """Take back a bot Switch made for a connection that wasn't kept:
    renamed out of the way first, so an organization that requires unique
    names doesn't keep its name from the next try, then deactivated."""
    async with zulip_client.account_client(
        new.server_url, new.owner_email, new.owner_api_key, outbound_policy
    ) as http:
        await deactivate_bot(http, user_id, renamed_from=new.new_bot_name)
    logger.warning(
        "Deactivated Zulip bot %s at %s, made for a connection that wasn't kept",
        user_id,
        new.server_url,
    )


async def provisioned(
    connection_config: dict[str, object], *, outbound_policy: OutboundPolicy
) -> ProvisionedConfig:
    """The connection's settings with the Switch bot made, where they name
    one to make (`NEW_BOT_NAME`) instead of a bot made in Zulip: the person's
    account makes it, and stays the agent bots owner, so each agent gets a
    bot of its own too. Settings that name none are returned as they are.
    Settings that say which bot Switch made (`MADE_BOT_ID`) are refused."""
    if MADE_BOT_ID in connection_config:
        raise BridgeCredentialError(MADE_BOT_SET)
    if NEW_BOT_NAME not in connection_config:
        return ProvisionedConfig(config=connection_config, undo=None)
    if any(connection_config.get(key) for key in ("bot_email", "api_key")):
        raise BridgeCredentialError(BOT_AND_NEW_BOT)
    if not all(connection_config.get(key) for key in ("owner_email", "owner_api_key")):
        raise BridgeCredentialError(NEW_BOT_NEEDS_ACCOUNT)
    try:
        new = ZulipNewBot.model_validate(connection_config)
    except ValidationError as exc:
        raise BridgeCredentialError(_first_error(exc)) from exc
    bot = await make_bot(new, outbound_policy=outbound_policy)
    config = {
        key: value for key, value in connection_config.items() if key != NEW_BOT_NAME
    }
    config.update(
        server_url=new.server_url,
        bot_email=bot.email,
        api_key=bot.api_key,
        owner_email=new.owner_email,
        owner_api_key=new.owner_api_key,
        made_bot_id=bot.user_id,
    )

    async def undo() -> None:
        await unmake_bot(new, bot.user_id, outbound_policy=outbound_policy)

    return ProvisionedConfig(config=config, undo=undo)
