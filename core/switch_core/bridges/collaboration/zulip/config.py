"""What a Zulip connection is configured with, and what Switch reads back
about the organization and the bot before it connects."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, field_validator, model_validator

from switch_core.bridges.collaboration.models import BridgeConnectionConfig

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

#: The oldest Zulip Switch works with: 11.0, the first with the per-channel
#: topic rules general chat has to follow.
MIN_FEATURE_LEVEL = 392
MIN_VERSION = "11.0"

#: Zulip's own number for a Generic bot, the one kind that hears every
#: message in its channels and can post anywhere it may.
GENERIC_BOT = 1

TurnMode = Literal["live", "reactions"]


def canonical_origin(value: str) -> str:
    """An https origin with nothing after it; plain http only on this machine.

    Raises `ValueError` with a sentence for the person otherwise."""
    parts = urlsplit(value.strip())
    host = (parts.hostname or "").lower()
    loopback = host in _LOOPBACK_HOSTS or host.endswith(".localhost")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError("The server URL must start with https://.")
    if not host or parts.path.strip("/") or parts.query or parts.fragment:
        raise ValueError(
            "The server URL is the organization's address alone, with no path."
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "The server URL must not carry a user name or password; the bot's "
            "email and API key go in their own fields."
        )
    netloc = f"[{host}]" if ":" in host else host
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    origin = f"{parts.scheme}://{netloc}"
    if not _a_host_name(host, origin):
        raise ValueError("The server URL's address isn't a valid host name.")
    return origin


def _a_host_name(host: str, origin: str) -> bool:
    """Whether `host` is a name that can be looked up: no label empty or too
    long, and one written as an A-label (`xn--`) a real one."""
    try:
        host.encode("idna")
        # Encoding takes any `xn--` label as it is; reading the host decodes it.
        httpx.URL(origin).host
    except (UnicodeError, httpx.InvalidURL):
        return False
    return True


class ZulipConnectionConfig(BridgeConnectionConfig):
    server_url: str = Field(
        title="Server URL",
        description="Your Zulip organization's address, for example https://chat.example.com.",
    )
    bot_email: str = Field(
        title="Bot email",
        description="The email Zulip shows for the bot, under Personal settings, Bots.",
    )
    api_key: str = Field(
        title="Bot API key",
        description="The bot's API key: key= in its zuliprc, from its row under Personal settings, Bots.",
    )
    # A person's account, so Switch can make each agent a bot of its own: the
    # one way an agent's posts carry its name and picture on Zulip. Without
    # it every agent posts through the bot above, its name in bold.
    owner_email: str | None = Field(
        default=None,
        title="Agent bots owner email",
        description=(
            "Optional. The email of a Zulip account allowed to create bots. "
            "Switch creates one bot per agent with it, so each agent posts with "
            "its own name and picture and completes on @."
        ),
    )
    owner_api_key: str | None = Field(
        default=None,
        title="Agent bots owner API key",
        description="That account's API key, from its zuliprc.",
    )

    @field_validator("server_url")
    @classmethod
    def _an_https_origin(cls, value: str) -> str:
        return canonical_origin(value)

    @field_validator("api_key")
    @classmethod
    def _a_key(cls, value: str) -> str:
        key = zuliprc_key(value)
        if not key:
            raise ValueError(
                "The bot's API key is missing: it's the key in the bot's zuliprc."
            )
        return key

    @field_validator("bot_email")
    @classmethod
    def _an_email(cls, value: str) -> str:
        email = value.strip()
        if "@" not in email:
            raise ValueError("The bot email is the address Zulip shows for the bot.")
        return email

    @field_validator("owner_email")
    @classmethod
    def _an_owner_email(cls, value: str | None) -> str | None:
        email = (value or "").strip()
        if email and "@" not in email:
            raise ValueError(
                "The agent bots owner email is the address of a Zulip account."
            )
        return email or None

    @field_validator("owner_api_key")
    @classmethod
    def _an_owner_key(cls, value: str | None) -> str | None:
        return zuliprc_key(value or "") or None

    @model_validator(mode="after")
    def _an_owner_whole(self) -> ZulipConnectionConfig:
        if (self.owner_email is None) != (self.owner_api_key is None):
            raise ValueError(
                "The agent bots owner needs both an email and an API key, or neither."
            )
        if self.owner_email is not None and _same_account(
            self.owner_email, self.bot_email
        ):
            raise ValueError(
                "The agent bots owner is a person's account, not the Switch bot."
            )
        return self


def zuliprc_key(value: str) -> str:
    """The key, also when pasted as the zuliprc's `key=` line: a key is
    letters and digits, so never holds `=`."""
    key = value.strip()
    name, equals, after = key.partition("=")
    if equals and name.strip() == "key":
        key = after.strip()
    return key


def _same_account(one: str, other: str) -> bool:
    return one.strip().casefold() == other.strip().casefold()


@dataclass(frozen=True)
class ZulipServerInfo:
    """What a Zulip server says about itself, before anyone signs in."""

    #: The organization's canonical address, from `/server_settings`.
    realm_url: str
    realm_name: str
    zulip_version: str
    feature_level: int
    #: Whether Switch works with it: `feature_level` >= `MIN_FEATURE_LEVEL`.
    supported: bool


@dataclass(frozen=True)
class ZulipSetupCheck:
    """A bot's credentials, checked: whose bot it is and how turns will show."""

    server: ZulipServerInfo
    bot_full_name: str
    bot_email: str
    #: The bot's owner, as Zulip names them; None where Zulip names nobody.
    owner_name: str | None
    #: The account that makes the agents' bots, as Zulip names it; None
    #: where the connection names none, and every agent posts through the bot.
    agent_bots_owner_name: str | None
    #: "live" where the organization lets anyone edit their messages at any
    #: time, so a turn's status message is edited as it moves; "reactions"
    #: everywhere else.
    turn_mode: TurnMode


def turn_mode(*, editing_allowed: bool, edit_limit_seconds: int | None) -> TurnMode:
    """The turn mode an organization's edit settings give."""
    return "live" if editing_allowed and edit_limit_seconds is None else "reactions"
