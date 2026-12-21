"""A Signal connection's settings, in its two modes, and the checks on them.

- `own_connection`: the workspace runs signal-cli itself. Its daemon's
  address and secret, and the account on it, are the workspace's to enter.
  The connection claims the daemon's address, never the account: an own
  daemon is the workspace's, so what it says about accounts proves nothing.
- `shared`: the official app, on the server's own daemon. Only the
  account's ACI, written by the install flow; the install row is the claim.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import (
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core.core_schema import ValidatorFunctionWrapHandler

from switch_core.bridges.collaboration.models import (
    BridgeConnectionConfig,
    BridgeCredentialError,
)
from switch_core.bridges.collaboration.signal.daemon import (
    METHOD_NOT_FOUND,
    SignalAccount,
    SignalDaemon,
    SignalDaemonError,
    SignalDaemonUnauthorized,
    SignalHostRefused,
    daemon_origin,
    is_server_daemon,
    normalize_aci,
    server_daemon_addresses,
)
from switch_core.outbound import OutboundPolicy, OutboundURLRefused

E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")
ACI = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: The release that fixed events missed before the first client connected
#: to the stream, which every connection here relies on.
MIN_VERSION = (0, 14, 11)

#: Settings an earlier release of this connection had, which mark a bridge
#: set up before the dedicated-account model.
LEGACY_KEYS = frozenset({"allowed_senders", "default_agent"})

EventDelivery = Literal["own_connection", "shared"]


def stored_before_v5(config: Mapping[str, object]) -> bool:
    """Whether a connection's stored settings are an earlier release's: they
    carry its keys, or no `event_delivery`, which every connection stored
    since has."""
    return bool(LEGACY_KEYS & set(config)) or "event_delivery" not in config


def clean_daemon_url(value: str | None) -> str | None:
    """A daemon address as entered, trimmed, or None for a blank one. Raises
    `ValueError`, in words for whoever typed it, for anything but a bare
    http(s) origin."""
    if value is None:
        return None
    value = value.strip().rstrip("/")
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            "write the address as https://host:port, e.g. https://signal.example.com"
        )
    if parts.path or parts.query or parts.fragment:
        raise ValueError("give only the daemon's address, without /api/v1/... after it")
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "daemon_url must not carry a username or password; put the "
            "secret in daemon_secret"
        )
    try:
        parts.port
    except ValueError as exc:
        raise ValueError(f"daemon_url has an invalid port: {exc}") from exc
    return value


class SignalConnectionConfig(BridgeConnectionConfig):
    # The own-mode form requires both. The model allows them absent because
    # the install flow writes shared connections without them; the validator
    # below is what decides.
    model_config = ConfigDict(
        hide_input_in_errors=True,
        json_schema_extra={"required": ["daemon_url", "account"]},
    )

    daemon_url: str | None = Field(
        default=None,
        title="signal-cli daemon address",
        description=(
            "Where your signal-cli daemon (`signal-cli daemon --http`, in "
            "multi-account mode) or the token proxy in front of it listens, "
            "e.g. https://signal.example.com. A public address must use https."
        ),
    )
    daemon_secret: str | None = Field(
        default=None,
        title="Daemon secret",
        description=(
            "The token your proxy in front of signal-cli requires, sent as a "
            "Bearer token. Required unless the daemon is on a private host "
            "this server's operator allows."
        ),
        json_schema_extra={"format": "password"},
    )
    account: str = Field(
        title="Signal account",
        description=(
            "The account on that daemon this connection uses: its phone "
            "number (+15551234567), or its ACI, which an account made without "
            "a phone number has only. Use an account kept for Switch, not "
            "anyone's personal Signal."
        ),
    )
    #: The account's phone number, to name the connection and tell people
    #: where to write. Written by the install flow for a shared connection;
    #: an own connection reads it off `account`.
    number: SkipJsonSchema[str | None] = None
    #: How this connection reaches its daemon, decided by how it was set up:
    #: `own_connection` from the form, `shared` by the official app's install.
    event_delivery: SkipJsonSchema[EventDelivery] = "own_connection"

    _pre_v5: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _note_earlier_release(
        cls, data: Any, handler: ValidatorFunctionWrapHandler
    ) -> SignalConnectionConfig:
        """Remember whether these settings were stored by an earlier release
        (`stored_before_v5`)."""
        config: SignalConnectionConfig = handler(data)
        if isinstance(data, Mapping):
            config._pre_v5 = stored_before_v5(data)
        return config

    @field_validator("daemon_url")
    @classmethod
    def _daemon_url(cls, value: str | None) -> str | None:
        return clean_daemon_url(value)

    @field_validator("daemon_secret")
    @classmethod
    def _daemon_secret(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @field_validator("account")
    @classmethod
    def _account(cls, value: str) -> str:
        value = value.strip()
        if E164.fullmatch(value):
            return value
        aci = normalize_aci(value)
        if aci is not None:
            return aci
        raise ValueError(
            "write the account as its phone number in E.164 form "
            "(+15551234567) or as its ACI; an account made without a phone "
            "number has only its ACI"
        )

    @model_validator(mode="after")
    def _settings_match_delivery(self) -> SignalConnectionConfig:
        """Refuse the half-states that look configured and cannot work.

        An own connection with no daemon address reaches nothing. A shared
        connection carrying one would point the official app's account at an
        address its workspace chose, and it is known by its ACI alone."""
        if self.event_delivery == "own_connection":
            if self.daemon_url is None:
                raise ValueError(
                    "daemon_url is required: it is where Switch reaches your "
                    "signal-cli daemon."
                )
            if E164.fullmatch(self.account):
                self.number = self.account
            else:
                self.number = None
            return self
        if self.daemon_url is not None or self.daemon_secret is not None:
            raise ValueError(
                "a connection on the official Signal app carries no daemon_url "
                "or daemon_secret; the server's daemon is server config."
            )
        if not ACI.fullmatch(self.account):
            raise ValueError(
                "a connection on the official Signal app names its account by ACI."
            )
        if self.number is not None and not E164.fullmatch(self.number):
            raise ValueError("number is the account's phone number in E.164 form.")
        return self

    @property
    def shared(self) -> bool:
        return self.event_delivery == "shared"

    @property
    def pre_v5(self) -> bool:
        """Stored by an earlier release, which this one will not run: see
        `SignalAdapter.start`."""
        return self._pre_v5


def claimed_daemon(config: SignalConnectionConfig) -> str | None:
    """What an own connection claims: its daemon's address. A shared one
    claims nothing here; its install row is the claim."""
    if config.shared or config.daemon_url is None:
        return None
    return daemon_claim(config.daemon_url)


def daemon_claim(daemon_url: str) -> str:
    """The claim a connection to the daemon at `daemon_url` holds on the
    whole server: its origin, so two spellings of one address are one."""
    return f"signal-cli daemon {daemon_origin(daemon_url)}"


def editable_keys(config: Mapping[str, object]) -> frozenset[str]:
    if config.get("event_delivery") == "shared":
        return frozenset()
    return frozenset({"daemon_url", "daemon_secret", "account"})


SECRET_FOR_ANOTHER_DAEMON = (
    "Enter the daemon's secret again to point this connection at another "
    "address: Switch never sends the secret it keeps anywhere but the address "
    "it was given for."
)


def edit_needs_secret(
    current: Mapping[str, object], changes: Mapping[str, object]
) -> str | None:
    """Why an edit of an own connection's settings (`changes`, as sent) must
    carry the daemon's secret again: it points the connection at another
    daemon while a secret is kept, and checking the edit sends that secret,
    as a Bearer token, to the new address. An edit that sets the secret, or
    clears it, sends the kept one nowhere. An address that does not parse is
    left to the settings' own check, which refuses it before anything is
    sent."""
    if "daemon_secret" in changes or not current.get("daemon_secret"):
        return None
    new, old = changes.get("daemon_url"), current.get("daemon_url")
    if not isinstance(new, str) or not isinstance(old, str):
        return None
    try:
        if daemon_origin(new) == daemon_origin(old):
            return None
    except ValueError:
        return None
    return SECRET_FOR_ANOTHER_DAEMON


@dataclass(frozen=True)
class OwnDaemonCheck:
    version: str
    accounts: list[SignalAccount]


def parse_version(version: str) -> tuple[int, ...]:
    """The leading numbers of a signal-cli version (`0.14.11`,
    `0.14.11-SNAPSHOT`); empty for one that starts with none."""
    numbers: list[int] = []
    for part in re.split(r"[.\-+]", version.strip()):
        if not part.isdigit():
            break
        numbers.append(int(part))
    return tuple(numbers)


#: How long checking a workspace's own daemon may take in all, so its answer
#: comes before the dashboard and Console give up on the request (30 s).
CHECK_DEADLINE_SECONDS = 20.0


async def check_own_daemon(
    daemon_url: str, daemon_secret: str | None, policy: OutboundPolicy
) -> OwnDaemonCheck:
    """`_check_own_daemon`, given `CHECK_DEADLINE_SECONDS` in all."""
    try:
        async with asyncio.timeout(CHECK_DEADLINE_SECONDS):
            return await _check_own_daemon(daemon_url, daemon_secret, policy)
    except TimeoutError as exc:
        raise BridgeCredentialError(
            f"The daemon at {daemon_url} didn't answer within "
            f"{CHECK_DEADLINE_SECONDS:.0f} seconds. Check the address, that "
            "it's running, and that this server can reach it."
        ) from exc


async def _check_own_daemon(
    daemon_url: str, daemon_secret: str | None, policy: OutboundPolicy
) -> OwnDaemonCheck:
    """Check a workspace's own daemon can be used, and list its accounts.

    Raises `BridgeCredentialError` in words for the admin who entered it:
    the address refused by the server's outbound policy, the server's own
    daemon, a public address without https or a secret, unreachable, the
    secret refused, signal-cli's Host rule, a release older than
    `MIN_VERSION`, or a daemon started for one account (`-a`), which has
    neither `listAccounts` nor linking."""
    parts = urlsplit(daemon_url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if is_server_daemon(daemon_url):
        raise BridgeCredentialError(
            "That address is this server's own Signal daemon. Connect with the "
            "official Signal app instead."
        )
    try:
        addresses = await policy.resolve(host, port)
    except OutboundURLRefused as exc:
        raise BridgeCredentialError(
            f"This server won't connect to that daemon address: {exc}"
        ) from exc
    if {(a, port) for a in addresses} & await server_daemon_addresses():
        raise BridgeCredentialError(
            "That address is this server's own Signal daemon. Connect with the "
            "official Signal app instead."
        )
    public = any(ipaddress.ip_address(a).is_global for a in addresses)
    if public and parts.scheme != "https":
        raise BridgeCredentialError(
            f"{host} is a public address, so the daemon must be reached over "
            "https: anyone on the way could read the secret and the messages."
        )
    if public and not daemon_secret:
        raise BridgeCredentialError(
            f"{host} is a public address, so the daemon needs a secret: a "
            "signal-cli anyone can reach with no secret is an open Signal "
            "account. Put a token proxy in front of it (Switch's image has one) "
            "and enter its token."
        )
    daemon = SignalDaemon.for_workspace(daemon_url, daemon_secret, policy)
    try:
        version = await daemon.version()
        if parse_version(version) < MIN_VERSION:
            raise BridgeCredentialError(
                f"That daemon runs signal-cli {version}. Switch needs "
                f"{'.'.join(map(str, MIN_VERSION))} or later."
            )
        try:
            accounts = await daemon.check_accounts()
        except SignalDaemonError as exc:
            if exc.code == METHOD_NOT_FOUND:
                raise BridgeCredentialError(
                    "That daemon was started for one account (`-a`), which has "
                    "no account list and can't link a phone. Start it without "
                    "`-a`, in multi-account mode."
                ) from exc
            raise
    except SignalDaemonUnauthorized as exc:
        raise BridgeCredentialError(
            "The daemon refused the secret. Check it against the token your "
            "proxy requires."
        ) from exc
    except SignalHostRefused as exc:
        raise BridgeCredentialError(
            "signal-cli refused the request because of its Host rule: it "
            "answers only requests addressed to localhost. Reach it through a "
            "proxy that sets Host to localhost, or bind it to 0.0.0.0 behind "
            "one."
        ) from exc
    except SignalDaemonError as exc:
        raise BridgeCredentialError(
            f"The daemon answered with an error: {exc}. Check it is signal-cli's "
            "HTTP daemon."
        ) from exc
    except OutboundURLRefused as exc:
        raise BridgeCredentialError(
            f"This server won't connect to that daemon address: {exc}"
        ) from exc
    except httpx.HTTPError as exc:
        raise BridgeCredentialError(
            f"Could not reach the daemon at {daemon_url}: {exc!r}. Check the "
            "address and that it's running."
        ) from exc
    finally:
        await daemon.aclose()
    return OwnDaemonCheck(version=version, accounts=accounts)


def find_account(accounts: list[SignalAccount], account: str) -> SignalAccount | None:
    """The account named `account` (a number or an ACI) among `accounts`."""
    wanted = normalize_aci(account)
    for candidate in accounts:
        if wanted is not None and normalize_aci(candidate.aci) == wanted:
            return candidate
        if candidate.number is not None and candidate.number == account:
            return candidate
    return None
