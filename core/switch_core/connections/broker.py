"""The credential broker: where a service token is decided, issued and recorded.

An agent may use a service when its owner has connected an account there and
granted it to the agent. The broker is the only code that decrypts a
connection's secret, and it keeps four seams narrow, so each can be tested on
its own and none assumes where tokens go next:

- **Connection credential** (`_access_token`): a usable vendor access token
  for a connection. Decrypt, refresh under the connection's lock when the
  cached token expires within five minutes (fifteen for a pass-through
  service, whose agents are handed that token itself), store the new pair,
  commit. One owner's agents share one token and one refresh. A credential
  the owner pasted in place of a sign-in is never refreshed: it is checked at
  the vendor's MCP server instead, under the same lock, and a refusal marks
  the connection as needing a new one.
- **Grant decision** (`decide`): the ordered checks every issuance runs,
  returning what the grant allows or raising a coded `ServiceError`.
- **Delivery** (`issue`): the only code, with the adapter's `issue` and
  `revoke_issued`, that knows a token goes to the agent.
- **Records**: every token issued is recorded here, under the connection's
  lock, so a disconnect or a removed grant always covers it.

What can be revoked is revoked by `revoke_pending`, once after each access
change the broker makes and on a five-minute tick (`connections/maintenance.py`)
for changes made elsewhere: an agent deleted, an owner removed from the
workspace.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import exists, func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    GrantResourceAdapter,
    GrantResources,
    IssuedToken,
    IssueRequest,
    PastingAdapter,
    ReauthorizationRequiredError,
    ServiceAdapter,
    ServiceAdapterError,
    ServiceUnavailableError,
    ToolAnnotation,
    ToolAnnotationAdapter,
    ToolLabelAdapter,
)
from switch_core.connections.adapters.api_key import ApiKeyAdapter
from switch_core.connections.adapters.github import GitHubAdapter, PlacementStale
from switch_core.connections.adapters.github_placement import (
    Placement,
    grant_state,
    missing_repositories,
)
from switch_core.connections.adapters.oauth import OAuthAdapter, credential_words
from switch_core.connections.app_credentials import (
    app_kind,
    cannot_work_here,
    github_needs_https,
    needs_public_url,
    not_set_up,
    reads_only,
)
from switch_core.connections.custom import (
    SLUG_PREFIX,
    CustomConnectors,
    WithCustom,
    keyless,
)
from switch_core.connections.loader import (
    CATALOG,
    TOKEN_PLACEHOLDER,
    AccessLevel,
    ChoicesError,
    Connection,
    ConnectionDefinition,
    ConnectionMethod,
    DestructiveMode,
    McpServer,
    PasteMethod,
    PasteMethodName,
    TokenPolicy,
    app_name,
    app_owner,
    render,
)
from switch_core.connections.organization_apps import (
    OrganizationApp,
    OrganizationApps,
)
from switch_core.connections.registry import every_scope
from switch_core.connections.sandbox_snapshots import load_snapshot_tools
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    Room,
    ServiceConnection,
    ServiceGrant,
    ServiceTokenIssuance,
    WorkflowDraft,
    require_tenant_id,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.standing import stands_in
from switch_core.db.stores.custom_connector_store import CustomConnectorStore
from switch_core.db.stores.service_connection_store import (
    ServiceConnectionBusy,
    ServiceConnectionStore,
)
from switch_core.db.stores.workspace_service_store import (
    ServiceSwitch,
    WorkspaceServiceStore,
)
from switch_core.feature_flags import BETA_CONNECTORS
from switch_core.keys import Keyring
from switch_core.observability.catalogue import (
    SERVICE_GRANT_PLACEMENTS,
    SERVICE_TOKEN_REQUESTS,
)
from switch_core.observability.metrics import metrics
from switch_core.providers.github import GitHubLocated
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.shielded import finish_shielded
from switch_core.tenant_context import current_tenant_id

logger = logging.getLogger(__name__)

# The contract's reason codes (`docs/design/controller-contract-v1.md`, §9).
GRANT_MISSING = "grant_missing"
GRANT_ACCOUNT_CHANGED = "grant_account_changed"
# The grant's service reaches none of what it chose now (for GitHub, none of
# its repositories through the App in use); its owner can fix it.
GRANT_NO_ACCESS = "grant_no_access"
CONNECTOR_NOT_CONNECTED = "connector_not_connected"
CONNECTOR_REVOKED = "connector_revoked"
FORBIDDEN = "forbidden"
NOT_FOUND = "not_found"
INTERNAL = "internal"
VALIDATION_ERROR = "validation_error"
REASON_CODES = frozenset(
    {
        GRANT_MISSING,
        GRANT_ACCOUNT_CHANGED,
        GRANT_NO_ACCESS,
        CONNECTOR_NOT_CONNECTED,
        CONNECTOR_REVOKED,
        FORBIDDEN,
        NOT_FOUND,
        INTERNAL,
        VALIDATION_ERROR,
    }
)

TOKEN_LEEWAY = timedelta(seconds=60)
# When a connection's cached access token is renewed. A pass-through token is
# handed out as it is, and the agent host asks again once five minutes or less
# remain, so it is renewed earlier: ten minutes of margin over the host's own.
REFRESH_BEFORE = timedelta(minutes=5)
PASS_THROUGH_REFRESH_BEFORE = timedelta(minutes=15)
# However long the vendor's token lives, the agent host asks again within an
# hour, so every check runs at least hourly (`use_until`).
USE_WITHIN = timedelta(hours=1)
REVOCATION_BATCH = 8
# How long one revocation call keeps taking batches before it leaves the rest
# to the next: a bulk change (a stop, a disconnect, a member removed) queues
# more than one batch, and a token left for the five-minute tick may outlive
# its own hour before it is reached. Short of a request's own timeout
# (Console waits 30 s), with a batch's vendor calls (8 s) on top, so a slow
# disconnect or stop does not read as failed when it worked.
REVOCATION_BUDGET_SECONDS = 10.0
REVOCATION_CLAIM = timedelta(seconds=90)
VENDOR_CALL_SECONDS = 8
ACCESS_WARNING = "Some access already given out may remain for up to 1 hour."
UNREVOCABLE_UNKNOWN = (
    "Agents no longer have access. Your token may remain valid until it "
    "expires, but Switch will no longer use it."
)
SWITCHED_OFF = "Switched off here."
# A Google OAuth client id: its Cloud project's number, then the client's own
# part. Google ends an account's grant to the whole project when any one
# sign-in through any of the project's clients is revoked.
_GOOGLE_CLIENT_ID = re.compile(r"(\d+)-[0-9a-z]+\.apps\.googleusercontent\.com")
# A sign-in as `_shares_grant` compares them: (service, OAuth client, account
# id, choices).
_HeldSignIn = tuple[str, str | None, str | None, dict[str, str]]
# Why a connection needs reconnecting: the operator replaced the app it
# signed in through.
CLIENT_REPLACED = "client_replaced"
# Why a connection needs reconnecting: the vendor refused the credential the
# owner pasted.
TOKEN_REFUSED = "token_refused"
# Why a connection needs reconnecting: the token the owner pasted has no
# expiration date, which this server no longer allows
# (`ALLOW_NON_EXPIRING_KEYS` was on when it was pasted).
TOKEN_NEVER_EXPIRES = "token_never_expires"
# Why a connection needs reconnecting: it signed in through an app this
# server no longer has, though a pasted credential connects the service
# (GitHub whose App was taken away).
SIGN_IN_UNAVAILABLE = "sign_in_unavailable"
# Why a connection needs reconnecting: it was made with a pasted credential
# this server no longer takes (one that never expires, which it no longer
# allows).
METHOD_NOT_OFFERED = "method_not_offered"
# Why a connection needs reconnecting: this server now asks for other scopes
# than it was granted (`SERVICE_ACCESS_PROFILES`).
SCOPES_CHANGED = "scopes_changed"
# Why a connection needs reconnecting: it was made before its service asked
# for a choice it now needs (a site), so nothing says where to use it.
CHOICES_MISSING = "choices_missing"
# Why a connection needs reconnecting: the app it signs in through now pins
# another value (another Snowflake account or MCP server) than it was made for.
CHOICES_CHANGED = "choices_changed"


# Why a service can't be used on this server, for a client to act on; the
# reason beside it is the sentence people read.
UnavailableCode = Literal[
    # Not built yet: the catalog has it switched off.
    "coming_soon",
    # The operator switched it off on this server (`DISABLED_SERVICES`).
    "switched_off",
    # Its app can't be set up on this server: GitHub's needs an https address,
    # or plain http on this computer.
    "needs_https",
    # Its sign-ins return only to the server's own callback, and the server
    # has no public address (`GATEWAY_PUBLIC_URL`).
    "needs_public_url",
    # Its app is the operator's to set up, under Connector apps, and isn't.
    "app_not_set_up",
    # Nothing on this server connects it, and nothing the operator saves would.
    "not_set_up",
    # The workspace's organization saved its own app for it, and that app
    # can't be used; the server's is not used in its place.
    "organization_app_unusable",
    # It can be connected but not granted: its app is missing a part.
    "not_fully_set_up",
    # Its credential (a pasted key) never expires, so it is never handed to
    # an agent, and there is nothing to connect it for.
    "key_never_expires",
]


def organization_locked(name: str, enabled: bool) -> str:
    """Why a service's switch is out of a workspace's hands: its organization
    locked it on or off. What agents and the dashboard both say."""
    return (
        f"Your organization has {name} locked {'on' if enabled else 'off'} for its "
        "workspaces. An organization admin can change it in your organization's "
        "connector settings."
    )


# Whose app a service goes through in a workspace: its organization's, or
# the server's (which includes services with no app at all).
AppSource = Literal["organization", "server"]


@dataclass(frozen=True)
class _Choice:
    adapter: ServiceAdapter | None
    # Why the workspace's organization's app can't be used, where that app
    # is the one that applies.
    problem: str | None
    source: AppSource


def _paste_only(adapter: ServiceAdapter | None) -> bool:
    """Whether `adapter` takes only a pasted credential, with no app to sign
    in through (GitHub with no App set up)."""
    return isinstance(adapter, GitHubAdapter) and not adapter.app_set_up


def _app_choice(choice: _Choice) -> _Choice:
    """`choice` as it stands for signing in: without an adapter where its
    adapter takes only a pasted credential (GitHub with no App set up)."""
    if _paste_only(choice.adapter):
        return _Choice(None, choice.problem, choice.source)
    return choice


def _sign_in_gone(
    connection: ServiceConnection, adapter: ServiceAdapter | None
) -> bool:
    """Whether `connection` signed in through an app this server no longer
    has, where only a pasted credential connects its service now."""
    return not _pasted(connection) and _paste_only(adapter)


def _through_missing_app(name: str) -> str:
    return (
        f"{name} was connected through an app that is no longer set up on this "
        "server. Connect it again with a personal access token."
    )


def _client_replaced(
    connection: ServiceConnection, adapter: ServiceAdapter | None
) -> bool:
    """Whether `connection` signed in through a client other than the one
    `adapter` signs in through for the connection's choices, so it must
    reconnect. Unknown either side is no; a client Core registers for itself
    is known once this process has used it, to sign in or to refresh."""
    current = (
        None if adapter is None else adapter.current_client_id(dict(connection.choices))
    )
    return (
        connection.oauth_client_id is not None
        and current is not None
        and current != connection.oauth_client_id
    )


def _pins_changed(
    connection: ServiceConnection, adapter: ServiceAdapter | None
) -> bool:
    """Whether the app `adapter` signs in through pins a choice to another
    value than `connection` was made with, so it must reconnect."""
    if not isinstance(adapter, OAuthAdapter):
        return False
    return any(
        connection.choices.get(name) != value
        for name, value in adapter.pinned_choices.items()
    )


def _signed_in_again(
    previous: ServiceConnection | None,
    account_id: str,
    oauth_client_id: str | None,
    method: ConnectionMethod,
) -> bool:
    """Whether this is a sign-in through an app as `previous`'s own
    account, so the grants on it can be placed again where this sign-in
    reaches their repositories."""
    return (
        previous is not None
        and method == "oauth"
        and previous.account_id == account_id
        and oauth_client_id is not None
    )


def _app_switched(
    previous: ServiceConnection | None,
    account_id: str,
    oauth_client_id: str | None,
    method: ConnectionMethod,
) -> bool:
    """Whether a sign-in as `previous`'s own account goes through another
    app than `previous` did, so its grants were made through the old one."""
    return (
        _signed_in_again(previous, account_id, oauth_client_id, method)
        and previous is not None
        and previous.oauth_client_id != oauth_client_id
    )


@dataclass(frozen=True)
class _Placer:
    """What the app a sign-in went through reaches of the repositories the
    grants on it chose (`located`), to place them again; None, with why,
    where the vendor could not be asked."""

    adapter: GitHubAdapter
    located: GitHubLocated | None
    problem: str | None


def _scopes_changed(connection: ServiceConnection, entry: Connection) -> bool:
    """Whether `connection` was granted other scopes than a sign-in to
    `entry` asks for now, so it must reconnect: it lacks one its level needs,
    or holds one no level asks for. Only an entry with access profiles is
    checked, as only there does the server choose what a sign-in asks for
    (`SERVICE_ACCESS_PROFILES`)."""
    definition = entry.definition
    if not definition.access_profiles or definition.access is None:
        return False
    level = (
        definition.access.write
        if _consent(connection) == "write"
        else definition.access.read
    )
    granted = set(connection.granted_scopes)
    needed = set(level.scopes or []) if level is not None else set()
    return not needed <= granted or not granted <= set(every_scope(definition))


@dataclass(frozen=True)
class ServiceStanding:
    """What a service is in one workspace, read once: why it cannot be
    granted (None if it can), whether a person can connect it, and the
    adapter it goes through."""

    unavailable: Unavailable | None
    connectable: bool
    adapter: ServiceAdapter | None
    source: AppSource
    # Why a person cannot sign in to it here though a pasted credential
    # connects it (GitHub with no App set up), or None.
    sign_in_unavailable: Unavailable | None

    @property
    def server_setup_needed(self) -> bool:
        """Whether it, or signing in to it, waits on the operator setting up
        its app here."""
        return any(
            reason is not None and reason.code == "app_not_set_up"
            for reason in (self.unavailable, self.sign_in_unavailable)
        )

    def client_replaced(self, connection: ServiceConnection) -> bool:
        """Whether `connection` signed in through a client this workspace no
        longer uses for the service, so it must reconnect."""
        return _client_replaced(connection, self.adapter)

    def sign_in_gone(self, connection: ServiceConnection) -> bool:
        """Whether `connection` signed in through an app this workspace no
        longer has, so it must be connected again with a pasted credential."""
        return _sign_in_gone(connection, self.adapter)

    def pins_changed(self, connection: ServiceConnection) -> bool:
        """Whether this workspace's app now pins a choice to another value
        than `connection` was made with, so it must reconnect."""
        return _pins_changed(connection, self.adapter)


@dataclass(frozen=True)
class SignIn:
    """A connection's sign-in, kept to revoke it once the row is gone: its
    secret, the OAuth client it was made through, None for a key or a
    connection from before clients were recorded, and the choices it was
    made with (a vendor's site), whose client that is."""

    secret: ConnectionSecret = field(repr=False)
    oauth_client_id: str | None
    choices: dict[str, str]
    # How it was made (`oauth`, `token` or `keys`), which decides what the
    # revocation says where the vendor offers none.
    method: str
    # The vendor's id for the account, to find the connections Switch keeps
    # that revoking this sign-in would also end.
    account_id: str


@dataclass(frozen=True)
class Unavailable:
    code: UnavailableCode
    reason: str


class ServiceError(Exception):
    """A refusal in the contract's envelope: `{"error": {code, message, retryable}}`."""

    def __init__(
        self, status_code: int, code: str, message: str, *, retryable: bool
    ) -> None:
        super().__init__(message)
        if code not in REASON_CODES:
            raise ValueError(f"Unknown reason code: {code!r}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable

    def body(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
            }
        }


# Who reads a refusal: the person whose connection it is, acting for
# themselves, or an agent asking for a token on its owner's behalf.
Reader = Literal["owner", "agent"]


def _reconnect(name: str, why: str, reader: Reader) -> ServiceError:
    """The refusal for a connection that must be signed in again, worded for
    whoever reads it: the owner reconnects; an agent's owner must."""
    who = "Reconnect" if reader == "owner" else "The agent's owner must reconnect"
    return ServiceError(
        409,
        CONNECTOR_REVOKED,
        f"{why} {who} {name} in Switch Console, under Connectors.",
        retryable=False,
    )


class _MustReconnect(ServiceError):
    """A connection that must be signed in again, and why, raised where who
    will read the refusal is not known: `_access_token` words it for them."""

    def __init__(self, why: str) -> None:
        super().__init__(409, CONNECTOR_REVOKED, why, retryable=False)
        self.why = why


def _through_replaced_client(name: str) -> str:
    return f"{name} was connected through an app Switch no longer uses."


def _through_withdrawn_method(name: str) -> str:
    return f"{name} was connected in a way Switch no longer offers."


def _made_for_other_pins(name: str) -> str:
    return f"{name} was connected for another account or server than its app now uses."


def _connected_before_choices(name: str, missing: list[str]) -> str:
    asked = " and ".join(f"a {choice.replace('_', ' ')}" for choice in missing)
    return f"{name} was connected before it asked for {asked}."


@dataclass(frozen=True)
class Principal:
    """Who asks: a controller acting as the agent, or the agent's own key."""

    kind: Literal["controller", "agent_key"]
    controller_id: str | None
    controller_owner_id: str | None

    @classmethod
    def agent_key(cls) -> Principal:
        return cls("agent_key", None, None)

    @classmethod
    def controller(cls, controller_id: str, owner_id: str) -> Principal:
        return cls("controller", controller_id, owner_id)


@dataclass(frozen=True)
class GrantDecision:
    """What one grant allows, as every check before an issue found it."""

    grant_id: str
    grant_revision: int
    agent_id: str
    owner_id: str
    service: str
    access: AccessLevel
    reach: dict[str, Any]
    resources: dict[str, Any]
    tools: list[str]
    # Whether the owner's connection holds a credential they pasted.
    pasted: bool


@dataclass(frozen=True)
class ServiceToken:
    token: str = field(repr=False)
    # None for a credential the owner pasted, which its vendor ends on a date
    # Switch is not told.
    expires_at: datetime | None
    # When the holder must ask again: `expires_at`, or an hour after the
    # issue if that is sooner or there is none.
    use_until: datetime
    resources: dict[str, Any]
    # The grant's revision it was issued under: an agent host holding the
    # token compares it with the grants answer, and asks again once it moves.
    grant_revision: int
    # The repositories the grant chose that this token does not reach, each
    # {name, reason}: GitHub's, where the App no longer reaches them.
    missing_repositories: list[dict[str, Any]]


# A pasted key reaches whatever its vendor let it.
KEY_CONSENT: AccessLevel = "write"


@dataclass(frozen=True)
class CheckedKey:
    """A pasted key its vendor accepted: whose it is, what is stored, and
    the fields picked from a list beside it (a site)."""

    account_id: str
    label: str
    secret: ConnectionSecret = field(repr=False)
    choices: dict[str, str]


def _holds_token(secret: ConnectionSecret) -> bool:
    """Whether `secret` holds a token for the vendor to revoke: one without
    gives the revocation nothing to send, so it ends nothing."""
    refresh_token = secret.values.get("refresh_token")
    return bool(secret.access_token) or (
        isinstance(refresh_token, str) and bool(refresh_token)
    )


def _and_list(names: list[str]) -> str:
    """ "A", "A and B", "A, B and C"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _passes_through(entry: Connection) -> bool:
    """Whether `entry` hands its agents the owner's own token."""
    token = entry.definition.token
    return token is not None and token.kind == "pass_through"


def _on_or_off(entry: Connection, connection: ServiceConnection) -> bool:
    """Whether a grant on `connection` is on or off, at the connection's
    level: the agent gets the owner's own token, and the entry does not list
    its tools by level, so nothing narrower than the token could hold it. An
    entry that sorts them by level (its own lists, or the vendor's
    annotations) gives each grant a level, and its session host offers only
    that level's tools."""
    return (_passes_through(entry) and not entry.definition.tools_by_level) or _pasted(
        connection
    )


def _hands_out_keys(entry: Connection) -> bool:
    """Whether `entry` hands agents' session hosts its owner's key, which
    never expires (Marketo's)."""
    token = entry.definition.token
    return (
        entry.definition.adapter == "api_key"
        and not keyless(entry.definition)
        and token is not None
        and token.issued_to_agents
    )


def _handed_out_for_good(entry: Connection, method: str | None) -> bool:
    """Whether what `entry`'s agents were handed, connected by `method`,
    never expires: a key handed out (Marketo's), or a credential pasted a way
    that never expires (Datadog's API and application keys)."""
    if _hands_out_keys(entry):
        return True
    paste = None if method is None else entry.definition.auth.paste_method(method)
    return paste is not None and paste.expires == "never"


def _issued_to_agents(entry: Connection, allow_non_expiring_keys: bool) -> bool:
    """Whether `entry`'s credential may be handed to an agent: one that
    expires, or an api_key entry's key, which never does, where its entry
    gives it a lifetime and the server allows such keys."""
    token = entry.definition.token
    if token is None or not token.issued_to_agents:
        return False
    return (
        entry.definition.adapter != "api_key"
        or keyless(entry.definition)
        or allow_non_expiring_keys
    )


def _server_url(
    entry: Connection, server: McpServer, access: str, choices: dict[str, str]
) -> str:
    """Where a grant at `access` calls `server`: an OAuth entry's URL rendered
    with the connection's choices. An api_key entry's stays a template, which
    the session host fills from the fields its token carries."""
    url = server.url_for(access)
    if entry.definition.adapter != "oauth":
        return url
    return render(url, choices)


def _never_expires(name: str) -> str:
    return (
        f"{name} only issues keys that never expire, and this Switch server "
        "doesn't allow those."
    )


def _pasted_never_expires(name: str, method: PasteMethodName) -> str:
    what = "keys" if method == "keys" else "tokens"
    return f"{name} {what} never expire, and this Switch server doesn't allow those."


def _pasted_token_never_expires(name: str) -> str:
    return (
        f"This {name} token has no expiration date and only {name} can revoke "
        f"it, so Switch does not hand it to agents. Make one in {name} with an "
        "expiration date and paste that."
    )


def _pasted(connection: ServiceConnection) -> bool:
    """Whether the connection holds a credential its owner pasted (a token,
    or keys), not a sign-in."""
    return connection.method != "oauth"


def _pasted_refused(name: str, method: str) -> str:
    words, _ = credential_words(method)
    return f"{name} refused the pasted {words}."


def _paste_again(method: str) -> str:
    return "a new one" if method == "token" else "new ones"


def _lapsed(name: str, connection: ServiceConnection) -> str:
    """Why a connection that is no longer active stopped working."""
    if connection.error_code == CLIENT_REPLACED:
        return _through_replaced_client(name)
    if connection.error_code == TOKEN_REFUSED:
        return _pasted_refused(name, connection.method)
    if connection.error_code == TOKEN_NEVER_EXPIRES:
        return _pasted_token_never_expires(name)
    return f"The {name} sign-in was revoked or has lapsed."


def _level_reach(entry: Connection, access: AccessLevel) -> dict[str, Any] | None:
    """What the catalog says `access` reaches, or None where it has no such
    level. A key reaches whatever its vendor let it, at either level."""
    if entry.definition.adapter == "api_key":
        return {}
    levels = entry.definition.access
    level = None if levels is None else getattr(levels, access)
    return None if level is None else level.model_dump(exclude_none=True)


def _consent(connection: ServiceConnection) -> AccessLevel:
    return "write" if connection.consent == "write" else "read"


def _expiry(secret: ConnectionSecret) -> datetime:
    return datetime.fromtimestamp(secret.expires_at, UTC)


def _lifetime_words(seconds: int) -> str:
    if seconds == 3600:
        return "an hour"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} hours"
    return f"{seconds // 60} minutes"


def effective_tools(
    entry: Connection, access: AccessLevel, tool_mode: str, tools: list[str]
) -> list[str]:
    """The tools a grant gives: `allow` only those named, `deny` all but them."""
    level = entry.definition.level_tools(access)
    if tool_mode == "allow":
        return [tool for tool in level if tool in tools]
    return [tool for tool in level if tool not in tools]


def _narrows(
    before: tuple[str, dict[str, Any], str], after: tuple[str, dict[str, Any], str]
) -> bool:
    """Whether a replaced grant reaches less than it did, or another account.

    Tool lists do not count: they narrow what the agent is offered, not what
    an issued token can do.
    """
    old_access, old_resources, old_account = before
    new_access, new_resources, new_account = after
    if old_account != new_account or (old_access, new_access) == ("write", "read"):
        return True
    for key, old in old_resources.items():
        # A label read off the vendor, not a reach: a renamed repository.
        if key == "repository_names":
            continue
        new = new_resources.get(key)
        if isinstance(old, list) and isinstance(new, list):
            if not set(old) <= set(new):
                return True
        elif old != new:
            return True
    return False


def _issue_request(decision: GrantDecision) -> IssueRequest:
    return IssueRequest(
        service=decision.service,
        access=decision.access,
        reach=decision.reach,
        resources=decision.resources,
        pasted=decision.pasted,
    )


def _no_access(name: str, chosen: dict[str, Any]) -> ServiceError:
    """The refusal for a grant that reaches none of what it chose now."""
    missing = missing_repositories(chosen)
    listed = ", ".join(
        repo.get("name") or f"a repository with id {repo['id']}" for repo in missing
    )
    return ServiceError(
        403,
        GRANT_NO_ACCESS,
        f"This agent's {name} grant reaches none of its repositories through "
        f"the {name} App now ({listed}). Its owner can fix it on {name}'s page "
        "in Switch, under Connectors.",
        retryable=False,
    )


def _require_owners_controller(principal: Principal, owner_id: str | None) -> None:
    if principal.kind == "controller" and principal.controller_owner_id != owner_id:
        raise ServiceError(
            403,
            FORBIDDEN,
            "This controller belongs to someone other than the agent's owner.",
            retryable=False,
        )


@dataclass(frozen=True)
class GrantChoices:
    """What a grant of a service may ask for (`ServiceBroker.grant_choices`).
    `levels` is what `access` takes, empty where a grant is on or off;
    `gives` is what an on-or-off grant reaches on the owner's connection:
    "read" or "write" as they consented, "credential" for whatever a pasted
    token or keys allow, None with no connection."""

    levels: tuple[AccessLevel, ...]
    on_or_off: bool
    gives: Literal["read", "write", "credential"] | None


@dataclass(frozen=True)
class _GrantTerms:
    name: str
    adapter: ServiceAdapter
    access: AccessLevel
    reach: dict[str, Any]
    tool_mode: Literal["allow", "deny"]
    tools: list[str]
    on_or_off: bool
    pasted: bool


@dataclass(frozen=True)
class CheckedGrant:
    """A grant `check_grant_terms` found the owner can make: what to pass
    `set_grant` once the agent exists. `access` is None for a service whose
    grant is on or off."""

    service: str
    access: AccessLevel | None
    resources: dict[str, Any]


def get_service_broker(request: Request) -> ServiceBroker:
    """The broker `main` installs on the agent bridge and the gateway."""
    broker = getattr(request.app.state, "service_broker", None)
    if not isinstance(broker, ServiceBroker):
        raise RuntimeError("No service broker is installed on this app.")
    return broker


class ServiceBroker:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        keyring: Keyring,
        catalog: dict[str, Connection],
        adapters: dict[str, ServiceAdapter],
        organization_apps: OrganizationApps | None,
        disabled: dict[str, str],
        store: ServiceConnectionStore,
        token_retention: timedelta,
        workspace_services: WorkspaceServiceStore,
        workspace_gate: bool,
        public_url: str | None,
        allow_non_expiring_keys: bool | frozenset[str],
        feature_flags: Mapping[str, bool] | None = None,
    ) -> None:
        unknown = sorted(set(adapters) - set(catalog))
        if unknown:
            raise ValueError(f"Adapters for services not in the catalog: {unknown}")
        unknown = sorted(set(disabled) - set(catalog))
        if unknown:
            raise ValueError(
                f"DISABLED_SERVICES names services not in the catalog: {unknown}"
            )
        self._session_factory = session_factory
        self._keyring = keyring
        # The catalog's entries, and with `use_custom_connectors` the
        # workspaces' own connectors beside them.
        self._catalog: MutableMapping[str, Connection] = catalog
        self._shipped = catalog
        # The server's adapters, by service.
        self._adapters: MutableMapping[str, ServiceAdapter] = adapters
        self._custom: CustomConnectors | None = None
        # GitHub without an App, for a workspace whose organization saved one
        # that can't be used: a pasted token goes through no App, so it still
        # connects GitHub there, while signing in is refused with the reason.
        self._paste_only: dict[str, ServiceAdapter] = {
            slug: GitHubAdapter(entry.definition, None, None, read_only=False)
            for slug, entry in catalog.items()
            if entry.definition.adapter == "github" and entry.definition.auth.paste
        }
        # Organizations' own apps. Without them, organizations' service
        # settings do not count either.
        self._organization_apps = organization_apps
        self._organization_settings = organization_apps is not None
        # Switched off here, by service, with the reason people are shown.
        self._disabled = {
            service: reason or SWITCHED_OFF for service, reason in disabled.items()
        }
        # The operator's DISABLED_SERVICES, written before an entry was
        # replaced (`replaced_by`), keeps its replacements off too, unless
        # it names them itself.
        for slug, entry in catalog.items():
            for replacement in entry.definition.replaced_by:
                if slug in self._disabled and replacement not in self._disabled:
                    self._disabled[replacement] = self._disabled[slug]
        self._store = store
        self._token_retention = token_retention
        self._workspace_services = workspace_services
        # Whether a workspace admin's switch applies. The server always has it
        # on; a test's broker may leave it off.
        self._workspace_gate = workspace_gate
        # `GATEWAY_PUBLIC_URL`, which decides whether GitHub's App can work here.
        self._public_url = public_url
        # `ALLOW_NON_EXPIRING_KEYS`: whether a credential that never expires
        # (pasted in place of a sign-in with `expires: never`, or an api_key
        # entry's key handed to agents) is taken here: for every connector, or
        # only for those named.
        if isinstance(allow_non_expiring_keys, frozenset):
            unknown = sorted(allow_non_expiring_keys - set(catalog))
            if unknown:
                raise ValueError(
                    "ALLOW_NON_EXPIRING_KEYS names connectors the catalog does "
                    f"not have: {', '.join(unknown)}"
                )
        self._allow_non_expiring_keys = allow_non_expiring_keys
        self._feature_flags: dict[str, bool] = dict(feature_flags or {})
        # The access token being fetched for each connection, by (tenant,
        # owner, service), for callers that ask while it is.
        self._fetching: dict[tuple[str, str, str], asyncio.Task[AccessToken]] = {}

    @property
    def catalog(self) -> Mapping[str, Connection]:
        """The catalog as this server offers it: what people are shown and
        may connect."""
        return self._shipped

    def use_custom_connectors(self, custom: CustomConnectors) -> None:
        """Answer each workspace's own connectors by slug, beside the
        catalog's (`connections/custom.py`)."""
        self._custom = custom
        self._catalog = WithCustom(self._shipped, custom, lambda e: e.connection)
        self._adapters = WithCustom(self._adapters, custom, lambda e: e.adapter)

    @property
    def custom_connectors(self) -> CustomConnectors | None:
        return self._custom

    def catalog_entry(self, service: str) -> Connection | None:
        """`service`'s entry: the catalog's, or a custom connector's in the
        bound workspace; None for neither."""
        return self._catalog.get(service)

    def definition(self, service: str) -> ConnectionDefinition:
        """`service`'s definition, or the refusal that there is none."""
        return self._entry(service).definition

    def require_usable(self, service: str, user_id: str) -> None:
        """Refuse `service` to `user_id` where it is someone else's personal
        connector, as if there were none."""
        entry = None if self._custom is None else self._custom.get(service)
        if entry is not None and not entry.visible_to(user_id):
            raise ServiceError(
                404, NOT_FOUND, f"No service named {service!r}.", retryable=False
            )

    async def _require_usable_row(
        self, session: AsyncSession, service: str, user_id: str, *, lock: bool
    ) -> None:
        """`require_usable` against a custom connector's row rather than this
        process's copy, which a change in another process reaches late."""
        if service in self._shipped:
            return
        if not await CustomConnectorStore().usable_by(
            session, service, user_id, lock=lock
        ):
            raise ServiceError(
                404, NOT_FOUND, f"No service named {service!r}.", retryable=False
            )

    def is_enabled(self, service: str) -> bool:
        """Whether `service` is enabled in this deployment (catalog enabled
        and any gating feature flag is on)."""
        entry = self._catalog.get(service)
        if entry is None or not entry.definition.enabled:
            return False
        flag = entry.definition.feature_flag
        if flag is not None and not self._feature_flags.get(flag, False):
            return False
        return True

    def is_beta(self, service: str) -> bool:
        """Whether `service` is currently active behind `beta_connectors`."""
        entry = self._catalog.get(service)
        if entry is None or not self.is_enabled(service):
            return False
        return entry.definition.feature_flag == BETA_CONNECTORS

    def cimd_definition(self, service: str) -> ConnectionDefinition | None:
        """The definition of `service` if it is enabled, not switched off on
        this server, and uses Client ID Metadata Document (`registration: cimd`);
        otherwise None."""
        entry = self._shipped.get(service)
        if entry is None or not entry.definition.enabled:
            return None
        flag = entry.definition.feature_flag
        if flag is not None and not self._feature_flags.get(flag, False):
            return None
        if self.server_switched_off(service) is not None:
            return None
        oauth = entry.definition.auth.oauth
        if oauth is None or oauth.registration != "cimd":
            return None
        return entry.definition

    def require_level_enforcement(
        self,
        service: str,
        *,
        enforces: bool,
        enforces_destructive: bool | None = None,
    ) -> None:
        """Refuse a token for `service` to a session host that does not say it
        offers a grant only its level's tools, where the vendor's own labels
        or catalog classifications decide them: the token reaches every tool, so
        only the host holds a Read grant to reading, blocks destructive tools
        per `destructive_mode`, and keeps withheld tools away."""
        definition = self._entry(service).definition
        if not definition.uses_vendor_tool_labels:
            return
        if enforces and bool(enforces_destructive):
            return
        name = definition.name
        raise ServiceError(
            403,
            FORBIDDEN,
            f"Update Switch Console on this agent's machine to use {name}: this "
            f"version cannot hold an agent to its {name} access level.",
            retryable=False,
        )

    def _entry(self, service: str) -> Connection:
        entry = self._catalog.get(service)
        if entry is None or not self.is_enabled(service):
            raise ServiceError(
                404, NOT_FOUND, f"No service named {service!r}.", retryable=False
            )
        return entry

    async def sign_in(
        self, session: AsyncSession, service: str
    ) -> tuple[ConnectionDefinition, OAuthAdapter]:
        """The catalog entry and adapter a person signs in to `service`
        through, with Switch's generic OAuth flow (`connections/flows.py`)."""
        definition = self._entry(service).definition
        self._require_switched_on(service)
        if definition.adapter != "oauth":
            raise ServiceError(
                404,
                NOT_FOUND,
                f"{definition.name} is connected through its own sign-in.",
                retryable=False,
            )
        choice = await self._choose(session, service)
        if not isinstance(choice.adapter, OAuthAdapter):
            raise ServiceError(
                503,
                INTERNAL,
                self._reason(service, choice),
                retryable=False,
            )
        return definition, choice.adapter

    def require_connectable_anew(self, service: str) -> None:
        """Refuse a new connection to `service` where other entries replace
        it (`replaced_by`): its people connect those instead, while the
        connections it has keep working."""
        definition = self._entry(service).definition
        if not definition.replaced_by:
            return
        names = [self._entry(slug).definition.name for slug in definition.replaced_by]
        listed = (
            names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
        )
        raise ServiceError(
            403,
            FORBIDDEN,
            f"{definition.name} is replaced by {listed}. Connect "
            f"{'it' if len(names) == 1 else 'those'} instead.",
            retryable=False,
        )

    def server_switched_off(self, service: str) -> str | None:
        """Why the server switched `service` off for every workspace
        (`DISABLED_SERVICES`), or None where it did not."""
        return self._disabled.get(service)

    def _require_switched_on(self, service: str) -> None:
        reason = self._disabled.get(service)
        if reason is not None:
            raise ServiceError(403, FORBIDDEN, reason, retryable=False)

    async def require_workspace_enabled(
        self, session: AsyncSession, service: str
    ) -> None:
        """Refuse `service` where the operator switched it off on this server
        (`DISABLED_SERVICES`) or a workspace admin switched it off here. The
        server's switch applies with the workspace gate off too, and is
        checked first, so its reason is the one people see when both apply."""
        name = self._entry(service).definition.name
        self._require_switched_on(service)
        # A workspace's own connector is on in it: it has no switch.
        if not self._workspace_gate or service not in self._shipped:
            return
        switch = (
            await self._workspace_services.switches(
                session,
                [service],
                organizations=self._organization_settings,
            )
        )[service]
        if switch.enabled:
            return
        raise ServiceError(
            403,
            FORBIDDEN,
            organization_locked(name, enabled=False)
            if switch.locked
            else f"{name} is not enabled in this workspace. Ask a workspace admin; "
            "they switch it on under Connectors in Switch Console.",
            retryable=False,
        )

    async def workspace_disabled(self, session: AsyncSession) -> set[str]:
        """The services off in this workspace, by an admin's switch or the
        workspace's default; none with the gate off."""
        if not self._workspace_gate:
            return set()
        return await self._workspace_services.disabled_services(
            session, self._shipped, organizations=self._organization_settings
        )

    async def workspace_switches(
        self, session: AsyncSession
    ) -> dict[str, ServiceSwitch] | None:
        """Every service's switch in this workspace, and whose say it is;
        None with the gate off, where every service counts as on."""
        if not self._workspace_gate:
            return None
        return await self._workspace_services.switches(
            session, self._shipped, organizations=self._organization_settings
        )

    async def _choose(self, session: AsyncSession, service: str) -> _Choice:
        """The adapter `service` goes through in the bound workspace: its
        organization's app where it saved one, else the server's. `session`
        is bound to the workspace."""
        if not self.is_enabled(service):
            return _Choice(None, None, "server")
        app = await self.organization_app(session, service)
        if app is not None:
            adapter = app.adapter
            if adapter is None:
                adapter = self._paste_only.get(service)
            return _Choice(adapter, app.problem, "organization")
        return _Choice(self._adapters.get(service), None, "server")

    async def organization_app(
        self, session: AsyncSession, service: str
    ) -> OrganizationApp | None:
        """The app the bound workspace's organization saved for `service`, or
        None where the server's applies. `session` is bound to the workspace."""
        if self._organization_apps is None:
            return None
        return await self._organization_apps.for_workspace(
            session, require_tenant_id(), service
        )

    async def organization_app_of(
        self, tenant_id: str, service: str
    ) -> OrganizationApp | None:
        """`organization_app` for a workspace no signed-in request has bound,
        such as a browser's step of a sign-in, read in a session of its own."""
        if self._organization_apps is None:
            return None
        async with tenant_session(self._session_factory, tenant_id) as session:
            return await self._organization_apps.for_workspace(
                session, tenant_id, service
            )

    async def _here(self, session: AsyncSession, service: str) -> ServiceAdapter | None:
        """`service`'s adapter in the bound workspace, or None."""
        return (await self._choose(session, service)).adapter

    async def _adapter(self, session: AsyncSession, service: str) -> ServiceAdapter:
        """The adapter that issues for `service`, or the refusal saying why
        not: `_unavailable` decides, as it does what a session is given."""
        choice = await self._choose(session, service)
        unavailable = self._unavailable(service, choice)
        if unavailable is not None:
            raise ServiceError(503, INTERNAL, unavailable.reason, retryable=False)
        return self._refusing(service, choice)

    async def _refresher(self, session: AsyncSession, service: str) -> ServiceAdapter:
        """The adapter that keeps `service`'s connections signed in."""
        return self._refusing(service, await self._choose(session, service))

    def _refusing(self, service: str, choice: _Choice) -> ServiceAdapter:
        """`choice`'s adapter, or the refusal saying why there is none."""
        if choice.adapter is None:
            raise ServiceError(
                503,
                INTERNAL,
                choice.problem
                or f"{self._entry(service).definition.name} is not available here.",
                retryable=False,
            )
        return choice.adapter

    def _keys_allowed(self, service: str) -> bool:
        """Whether `service`'s credentials that never expire are taken here.
        A custom connector's always are: a key is the only way some servers
        take, and the person adding one chose it."""
        if service.startswith(SLUG_PREFIX):
            return True
        allowed = self._allow_non_expiring_keys
        return allowed if isinstance(allowed, bool) else service in allowed

    def paste_methods(self, service: str) -> list[PasteMethod]:
        """The credentials `service` takes pasted in place of a sign-in on
        this server: every one its entry lists, but one that never expires
        where the server does not allow those (`ALLOW_NON_EXPIRING_KEYS`)."""
        entry = self._catalog.get(service)
        if entry is None:
            return []
        return [
            method
            for method in entry.definition.auth.paste
            if method.expires == "vendor" or self._keys_allowed(service)
        ]

    def _method_refusal(
        self, definition: ConnectionDefinition, method: str
    ) -> str | None:
        """Why a connection made with `method` cannot be used on this server,
        or None where it can: a credential pasted in place of an OAuth
        sign-in that never expires, where the server does not allow such
        keys. One pasted a way the entry no longer lists is `method_withdrawn`
        instead, and an `api_key` entry's keys are held to its own rule
        (`key_never_expires`)."""
        if method == "oauth" or definition.adapter == "api_key":
            return None
        paste = definition.auth.paste_method(method)
        if (
            paste is not None
            and paste.expires == "never"
            and not self._keys_allowed(definition.slug)
        ):
            return _pasted_never_expires(definition.name, paste.name)
        return None

    # ── Grant decision ───────────────────────────────────────────────────────

    async def decide(
        self,
        session: AsyncSession,
        agent_id: str,
        principal: Principal,
        service: str,
    ) -> GrantDecision:
        """Run every issuance check, in order, in `session`."""
        return await self._decide(
            session, agent_id, principal, service, to_record=False
        )

    async def _decide(
        self,
        session: AsyncSession,
        agent_id: str,
        principal: Principal,
        service: str,
        *,
        to_record: bool,
    ) -> GrantDecision:
        entry = self._entry(service)
        await self.require_workspace_enabled(session, service)
        name = entry.definition.name
        if not _issued_to_agents(entry, self._keys_allowed(entry.definition.slug)):
            raise ServiceError(403, FORBIDDEN, _never_expires(name), retryable=False)
        tenant_id = require_tenant_id()
        agent = await session.scalar(
            select(Agent)
            .where(Agent.tenant_id == tenant_id, Agent.id == agent_id)
            .execution_options(populate_existing=True)
        )
        if agent is None:
            raise ServiceError(
                403, FORBIDDEN, "This agent is not in this workspace.", retryable=False
            )
        if agent.suspended_at is not None:
            raise ServiceError(
                403, FORBIDDEN, "This agent is suspended.", retryable=False
            )
        owner_id = await acting_owner_id(session, agent)
        if owner_id is None:
            raise ServiceError(
                403, FORBIDDEN, "This agent has no owner to act for.", retryable=False
            )
        if not await stands_in(session, tenant_id, owner_id):
            raise ServiceError(
                403,
                FORBIDDEN,
                "This agent's owner is no longer a member of the workspace.",
                retryable=False,
            )
        # Not locked: `_record` asks again under the connection's lock, which
        # a removal takes after the connector's row.
        await self._require_usable_row(session, service, owner_id, lock=False)
        grant = await (
            self._store.get_grant_to_record if to_record else self._store.get_grant
        )(session, agent_id, service)
        if grant is None:
            raise ServiceError(
                403,
                GRANT_MISSING,
                f"Agent {agent.name} has no {name} grant. Its owner can grant "
                f"{name} to it from the agent's page.",
                retryable=False,
            )
        if grant.owner_id != owner_id:
            raise ServiceError(
                403,
                FORBIDDEN,
                f"This agent's {name} grant was made by someone other than its owner.",
                retryable=False,
            )
        _require_owners_controller(principal, owner_id)
        if principal.kind == "controller" and not await session.scalar(
            select(
                exists().where(
                    AgentController.tenant_id == tenant_id,
                    AgentController.id == principal.controller_id,
                    AgentController.revoked_at.is_(None),
                )
                & exists().where(
                    AgentDefinition.tenant_id == tenant_id,
                    AgentDefinition.agent_id == agent_id,
                    AgentDefinition.controller_id == principal.controller_id,
                )
            )
        ):
            # Checked again as the token is recorded, so a revocation or a
            # move that lands while it is issued takes it back.
            raise ServiceError(
                403,
                FORBIDDEN,
                "This controller is revoked, or no longer hosts the agent.",
                retryable=False,
            )

        connection = await self._store.get_connection(session, owner_id, service)
        if connection is None:
            raise ServiceError(
                404,
                CONNECTOR_NOT_CONNECTED,
                f"The agent's owner has not connected {name}. Connect it in "
                "Switch Console, under Connectors.",
                retryable=False,
            )
        if connection.status != "active":
            if connection.error_code != TOKEN_REFUSED:
                raise _reconnect(name, _lapsed(name, connection), "agent")
            raise ServiceError(
                409,
                CONNECTOR_REVOKED,
                f"{_pasted_refused(name, connection.method)} The agent's owner "
                f"must paste {_paste_again(connection.method)} in Switch Console, "
                "under Connectors.",
                retryable=False,
            )
        if _scopes_changed(connection, entry):
            raise ServiceError(
                409,
                CONNECTOR_REVOKED,
                f"The agent's owner must reconnect {name}: Switch now asks "
                f"for other {name} access than the sign-in granted. Reconnect it "
                "in Switch Console, under Connectors.",
                retryable=False,
            )
        missing = self._choices_refusal(connection)
        if missing is not None:
            raise _reconnect(name, missing, "agent")
        standing = await self.standing(session, service)
        if standing.sign_in_gone(connection):
            raise _reconnect(name, _through_missing_app(name), "agent")
        if standing.pins_changed(connection):
            raise _reconnect(name, _made_for_other_pins(name), "agent")
        refusal = self._method_refusal(entry.definition, connection.method)
        if refusal is not None:
            raise ServiceError(403, FORBIDDEN, refusal, retryable=False)
        if grant.account_id != connection.account_id:
            raise ServiceError(
                409,
                GRANT_ACCOUNT_CHANGED,
                f"The {name} account connected now is not the one this grant was "
                f"made for. The owner must grant {name} to agent {agent.name} "
                "again.",
                retryable=False,
            )
        access: AccessLevel = (
            # An on/off grant takes the connection's level, as it is now.
            _consent(connection)
            if _on_or_off(entry, connection)
            else "write"
            if grant.access == "write"
            else "read"
        )
        # A pasted token does not go through the App, so the App's own
        # permissions do not bound it.
        read_only = None if _pasted(connection) else self.read_only(standing, service)
        if access == "write" and read_only is not None:
            raise ServiceError(403, FORBIDDEN, read_only, retryable=False)
        if access == "write" and connection.consent != "write":
            raise ServiceError(
                403,
                FORBIDDEN,
                f"This grant asks for write access, but the {name} connector "
                "allows only reading. Reconnect with write access, or make the "
                "grant read-only.",
                retryable=False,
            )
        # Server-side Sandbox dry-run enforcement: an agent in any active
        # sandbox room must never receive a write-scoped vendor token (such as a
        # GitHub write installation token or CLI write token). Downgrade to
        # read-only if the connector supports reading, or refuse write-only
        # token issuance outright.
        in_sandbox = bool(await self._agent_sandbox_rooms(session, agent_id))
        if in_sandbox and access == "write":
            if _level_reach(entry, "read") is not None:
                access = "read"
            else:
                raise ServiceError(
                    403,
                    FORBIDDEN,
                    f"{name} write tokens are blocked while this agent is in a Sandbox room.",
                    retryable=False,
                )
        reach = _level_reach(entry, access)
        if reach is None:
            raise ServiceError(
                403,
                FORBIDDEN,
                f"{name} has no {access} access level.",
                retryable=False,
            )
        return GrantDecision(
            grant_id=grant.id,
            grant_revision=grant.revision,
            agent_id=agent_id,
            owner_id=owner_id,
            service=service,
            access=access,
            reach=reach,
            resources=dict(grant.resources),
            tools=effective_tools(entry, access, grant.tool_mode, list(grant.tools)),
            pasted=_pasted(connection),
        )

    # ── Delivery ─────────────────────────────────────────────────────────────

    async def issue(
        self,
        session: AsyncSession,
        agent_id: str,
        principal: Principal,
        service: str,
    ) -> ServiceToken:
        """Issue the agent a token for `service`, to use for at most an hour.

        Ends `session`'s transaction before calling the vendor, and commits the
        issuance record in it.
        """
        outcome = INTERNAL
        try:
            token = await self._issue(session, agent_id, principal, service)
            outcome = "issued"
            log_security_event(
                SecuritySignal.SERVICE_TOKEN_ISSUED,
                tenant_id=current_tenant_id(),
                actor_user_id=None,
                target_type="agent",
                target_id=agent_id,
                agent_id=agent_id,
                room_id=None,
                details={
                    "service": service,
                    "principal": principal.kind,
                    "controller_id": principal.controller_id,
                },
            )
            return token
        except ServiceError as error:
            outcome = error.code
            raise
        finally:
            metrics().increment(
                SERVICE_TOKEN_REQUESTS,
                {
                    "connector": service if service in self._catalog else "unknown",
                    "outcome": outcome,
                },
            )

    async def _issue(
        self,
        session: AsyncSession,
        agent_id: str,
        principal: Principal,
        service: str,
    ) -> ServiceToken:
        decision = await self.decide(session, agent_id, principal, service)
        adapter = await self._adapter(session, service)
        # A GitHub grant is placed again when its placement stops holding,
        # and now and then while repositories are missing, so one added back
        # on GitHub comes back without anyone asking.
        placeable = isinstance(adapter, GitHubAdapter) and not decision.pasted
        grant = (
            await self._store.get_grant_by_id(session, decision.grant_id)
            if placeable
            else None
        )
        await session.commit()
        if placeable and not decision.resources:
            raise ServiceError(
                403,
                GRANT_NO_ACCESS,
                f"This grant was made for a pasted {self._entry(service).definition.name} "
                "token, so it names no repositories. Its owner can grant it to "
                "the agent again, choosing its repositories.",
                retryable=False,
            )
        placed = False
        if grant is not None and isinstance(adapter, GitHubAdapter):
            chosen = dict(grant.chosen_resources)
            if adapter.due_for_check(chosen, grant.reach_checked_at, datetime.now(UTC)):
                decision = await self._placed_decision(
                    session, agent_id, principal, service, decision
                )
                placed = True
            elif grant_state(chosen) == "no_access":
                raise _no_access(self._entry(service).definition.name, chosen)
        access = await self._access_token(
            decision.owner_id, service, adapter, reader="agent"
        )
        try:
            try:
                issued = await adapter.issue(access, _issue_request(decision))
            except PlacementStale as stale:
                if not placeable or placed:
                    raise ServiceError(
                        403, GRANT_NO_ACCESS, str(stale), retryable=False
                    ) from None
                decision = await self._placed_decision(
                    session, agent_id, principal, service, decision, stale=stale
                )
                try:
                    issued = await adapter.issue(access, _issue_request(decision))
                except PlacementStale as still:
                    raise ServiceError(
                        403, GRANT_NO_ACCESS, str(still), retryable=False
                    ) from None
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                decision.owner_id, service, error, reader="agent"
            ) from None
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except ServiceAdapterError as error:
            raise ServiceError(403, FORBIDDEN, str(error), retryable=False) from None
        definition = self._entry(service).definition
        policy = self._token_policy(service)
        if policy.max_lifetime is None:
            raise ServiceError(
                403, FORBIDDEN, _never_expires(definition.name), retryable=False
            )
        max_lifetime = timedelta(seconds=policy.max_lifetime)
        # The owner's own credential, handed out as it is: a pass-through
        # entry's token, or one the owner pasted for a minting entry (GitHub).
        owners_own = policy.kind == "pass_through" or decision.pasted
        if owners_own and (
            issued.token != access.token or issued.expires_at != access.expires_at
        ):
            # The lifetime checked below must be the vendor's own: the agent
            # holds the owner's token for as long as the vendor honours it.
            raise ServiceError(
                500,
                INTERNAL,
                f"{definition.name} handed out a token other than the owner's, or "
                "with another expiry, so it was not handed out.",
                retryable=False,
            )
        if owners_own and issued.revocable:
            # The owner's own token: revoking it would end their connection,
            # so it is never kept to revoke, nor taken back here.
            raise ServiceError(
                500,
                INTERNAL,
                f"{definition.name} handed out the owner's token as revocable, "
                "so it was not handed out.",
                retryable=False,
            )
        now = datetime.now(UTC)
        if issued.expires_at is None:
            # A credential the owner pasted, which only its vendor ends: the
            # catalog's lifetime bounds the sign-in's token, not it. It is
            # handed out for the hour, and checked again at the vendor then.
            if not decision.pasted:
                raise ServiceError(
                    500,
                    INTERNAL,
                    f"{definition.name} issued a token with no expiry, so it was "
                    "not handed out.",
                    retryable=False,
                )
            until = now + USE_WITHIN
        elif (
            policy.kind == "pass_through"
            and issued.expires_at > now + max_lifetime + TOKEN_LEEWAY
        ):
            # The owner's token outlives the cap only until enough of it has
            # run down, so asking again later succeeds. Nothing was handed out,
            # so there is nothing to discard or record.
            raise ServiceError(
                503,
                INTERNAL,
                f"{definition.name}'s current token lasts longer than "
                f"{_lifetime_words(policy.max_lifetime)}, so it is not handed "
                "out until it has less than that left.",
                retryable=True,
            )
        else:
            until = issued.expires_at
        try:
            if issued.expires_at is not None and not (
                now + TOKEN_LEEWAY
                < issued.expires_at
                <= now + max_lifetime + TOKEN_LEEWAY
            ):
                raise ServiceError(
                    500,
                    INTERNAL,
                    f"{definition.name} issued a token that does not expire within "
                    f"{_lifetime_words(policy.max_lifetime)}, so it was not "
                    "handed out.",
                    retryable=False,
                )
            await self._record(session, decision, principal, issued, until)
        except BaseException as error:
            await self._discard(
                adapter, decision, principal, issued, until, session, error
            )
            raise
        missing: list[dict[str, Any]] = []
        if placeable:
            current = await self._store.get_grant_by_id(session, decision.grant_id)
            await session.commit()
            if current is not None:
                missing = [
                    {"name": repo.get("name"), "reason": repo.get("reason")}
                    for repo in missing_repositories(dict(current.chosen_resources))
                ]
        return ServiceToken(
            issued.token,
            issued.expires_at,
            min(until, now + USE_WITHIN),
            issued.resources,
            decision.grant_revision,
            missing,
        )

    async def _placed_decision(
        self,
        session: AsyncSession,
        agent_id: str,
        principal: Principal,
        service: str,
        decision: GrantDecision,
        *,
        stale: PlacementStale | None = None,
    ) -> GrantDecision:
        """The decision once the agent's grant is placed again; refused with
        `grant_no_access` where it reaches none of its repositories now."""
        grant = await self.place_grant(
            session, decision.grant_id, actor_id=None, trigger="token"
        )
        chosen = dict(grant.chosen_resources)
        placed = await self.decide(session, agent_id, principal, service)
        await session.commit()
        if placed.resources.get("installation_id") is None:
            if missing_repositories(chosen):
                raise _no_access(self._entry(service).definition.name, chosen)
            raise ServiceError(
                403,
                GRANT_NO_ACCESS,
                "This grant reaches nothing now." if stale is None else str(stale),
                retryable=False,
            )
        return placed

    def _token_policy(self, service: str) -> TokenPolicy:
        policy = self._entry(service).definition.token
        if policy is None:
            raise ServiceError(
                500,
                INTERNAL,
                f"The catalog does not say what a {service} token is.",
                retryable=False,
            )
        return policy

    async def _record(
        self,
        session: AsyncSession,
        decision: GrantDecision,
        principal: Principal,
        issued: IssuedToken,
        until: datetime,
    ) -> None:
        """Record the token under the connection's lock, if nothing changed,
        as live until `until`.

        A disconnect or a removed grant takes the same lock, so either it
        commits first, the checks below fail and the token is discarded, or
        this record commits first and its revocation covers the token.
        """
        try:
            await self._store.lock_connection(
                session, decision.owner_id, decision.service
            )
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        current = await self._decide(
            session, decision.agent_id, principal, decision.service, to_record=True
        )
        if current != decision:
            raise ServiceError(
                503,
                INTERNAL,
                "The grant changed while the token was issued. Please retry.",
                retryable=True,
            )
        self._store.add_issuance(
            session,
            self._issuance(decision, principal, issued, until, revoke_requested=False),
        )
        await session.commit()

    def _issuance(
        self,
        decision: GrantDecision,
        principal: Principal,
        issued: IssuedToken,
        until: datetime,
        *,
        revoke_requested: bool,
    ) -> ServiceTokenIssuance:
        return ServiceTokenIssuance(
            tenant_id=require_tenant_id(),
            grant_id=decision.grant_id,
            agent_id=decision.agent_id,
            owner_id=decision.owner_id,
            service=decision.service,
            principal=principal.kind,
            controller_id=principal.controller_id,
            permissions=decision.reach,
            resources=issued.resources,
            expires_at=until,
            token_sha256=hashlib.sha256(issued.token.encode()).hexdigest(),
            encrypted_token=(
                self._keyring.encrypt(issued.token) if issued.revocable else None
            ),
            revoke_requested=revoke_requested,
            attempts=0,
        )

    async def _discard(
        self,
        adapter: ServiceAdapter,
        decision: GrantDecision,
        principal: Principal,
        issued: IssuedToken,
        until: datetime,
        session: AsyncSession,
        original: BaseException,
    ) -> None:
        """Take back a token that was issued but must not be handed out.

        Revoked at once where the vendor allows it. Otherwise, or if that
        fails, it is recorded in a session of its own, queued for revocation
        where it can be revoked, so it is neither lost nor live unrecorded.
        """
        tenant_id = require_tenant_id()

        async def cleanup() -> None:
            try:
                await session.rollback()
            except Exception:
                logger.error(
                    "Rollback failed while discarding a %s token; original failure: %r",
                    decision.service,
                    original,
                    exc_info=True,
                )
            if issued.revocable:
                try:
                    async with asyncio.timeout(VENDOR_CALL_SECONDS):
                        await adapter.revoke_issued(issued.token)
                    return
                except Exception as error:
                    logger.error(
                        "A discarded %s token could not be revoked; queueing it: "
                        "error_type=%s",
                        decision.service,
                        type(error).__name__,
                    )
            else:
                logger.warning(
                    "A discarded %s token cannot be revoked and stays valid until "
                    "%s; recording it. Original failure: %r",
                    decision.service,
                    "its vendor ends it"
                    if issued.expires_at is None
                    else issued.expires_at.isoformat(),
                    original,
                )
            try:
                async with tenant_session(
                    self._session_factory, tenant_id
                ) as record_session:
                    self._store.add_issuance(
                        record_session,
                        self._issuance(
                            decision, principal, issued, until, revoke_requested=True
                        ),
                    )
                    await record_session.commit()
            except Exception as record_error:
                logger.error(
                    "A discarded %s token could not be recorded: error_type=%s",
                    decision.service,
                    type(record_error).__name__,
                )

        try:
            await finish_shielded(cleanup())
        except asyncio.CancelledError:
            logger.warning(
                "Discarding a %s token finished after the caller was cancelled; "
                "original failure: %r",
                decision.service,
                original,
            )
            raise

    # ── Connection credential ────────────────────────────────────────────────

    async def _access_token(
        self, owner_id: str, service: str, adapter: ServiceAdapter, *, reader: Reader
    ) -> AccessToken:
        """A usable access token for the owner's connection, and its expiry.

        In a transaction of its own, which outlives the caller being
        cancelled: a rotating refresh spends the old refresh token, so the new
        one must be stored once the vendor has returned it.

        Callers asking for one connection at once share one fetch. The
        connection's lock still serialises refreshes, but every agent of an
        owner renewing together would otherwise each hold a database
        connection queued on that lock while one refresh takes its time, and
        give up at the lock's timeout. So a refusal to reconnect is worded
        here, for `reader`, rather than in the fetch they share.
        """
        key = (require_tenant_id(), owner_id, service)
        fetching = self._fetching.get(key)
        if fetching is None:
            fetching = asyncio.create_task(self._fresh_access_token(*key, adapter))
            self._fetching[key] = fetching
            fetching.add_done_callback(lambda done: self._fetched(key, done))
        try:
            return await asyncio.shield(fetching)
        except _MustReconnect as lapsed:
            name = self._entry(service).definition.name
            raise _reconnect(name, lapsed.why, reader) from None

    def _fetched(
        self, key: tuple[str, str, str], done: asyncio.Task[AccessToken]
    ) -> None:
        if self._fetching.get(key) is done:
            del self._fetching[key]
        # Its callers see a failure; one none of them stayed to see is logged.
        if not done.cancelled() and (error := done.exception()) is not None:
            if not isinstance(error, ServiceError):
                logger.error(
                    "Fetching a %s access token failed", key[2], exc_info=error
                )

    async def _fresh_access_token(
        self, tenant_id: str, owner_id: str, service: str, adapter: ServiceAdapter
    ) -> AccessToken:
        definition = self._entry(service).definition
        name = definition.name
        refresh = definition.auth.refresh
        before = (
            PASS_THROUGH_REFRESH_BEFORE
            if definition.token is not None and definition.token.kind == "pass_through"
            else REFRESH_BEFORE
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            try:
                await self._store.lock_connection(session, owner_id, service)
            except ServiceConnectionBusy as error:
                raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
            connection = await self._store.get_connection(session, owner_id, service)
            if connection is None:
                raise ServiceError(
                    404,
                    CONNECTOR_NOT_CONNECTED,
                    f"The agent's owner has not connected {name}.",
                    retryable=False,
                )
            if connection.status != "active":
                raise _MustReconnect(_lapsed(name, connection))
            if _client_replaced(connection, adapter):
                raise await self._replaced_client(session, owner_id, service)
            if _sign_in_gone(connection, adapter):
                raise _MustReconnect(_through_missing_app(name))
            if _pins_changed(connection, adapter):
                raise _MustReconnect(_made_for_other_pins(name))
            if self.method_withdrawn(connection):
                raise _MustReconnect(_through_withdrawn_method(name))
            missing = self._choices_refusal(connection)
            if missing is not None:
                raise _MustReconnect(missing)
            secret = self._secret(connection)
            if definition.adapter != "api_key" and _pasted(connection):
                return await self._checked_pasted(
                    session, owner_id, service, adapter, secret
                )
            token = secret.access_token
            fresh = secret.expires_at > time.time() + before.total_seconds()
            if refresh == "none" or (token is not None and fresh):
                if token is None:
                    raise ServiceError(
                        500,
                        INTERNAL,
                        f"The {name} connector holds no token.",
                        retryable=False,
                    )
                await session.commit()
                # A pasted key has no expiry: only its vendor ends it.
                if definition.adapter == "api_key":
                    return AccessToken(token, None)
                return AccessToken(token, _expiry(secret))
            try:
                renewed = await adapter.refresh(secret)
            except ServiceUnavailableError as error:
                raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
            except ServiceAdapterError as error:
                # A client Core registers for itself is known only once it is
                # used, so one registered anew since this sign-in shows here,
                # as the vendor refuses the old client's refresh token.
                if _client_replaced(connection, adapter):
                    raise await self._replaced_client(
                        session, owner_id, service
                    ) from None
                if not isinstance(error, ReauthorizationRequiredError):
                    raise ServiceError(
                        503, INTERNAL, str(error), retryable=False
                    ) from None
                await self._store.mark_needs_reauthorization(
                    session, owner_id, service, "refresh_refused"
                )
                await session.commit()
                raise _MustReconnect(str(error)) from None
            token = renewed.access_token
            if token is None:
                raise ServiceError(
                    500,
                    INTERNAL,
                    f"{name} returned no access token on refresh.",
                    retryable=False,
                )
            await self._store.replace_secret(
                session,
                owner_id,
                service,
                revision=connection.secret_revision,
                encrypted_secret=self._keyring.encrypt(json.dumps(renewed.values)),
            )
            await session.commit()
            return AccessToken(token, _expiry(renewed))

    async def _checked_pasted(
        self,
        session: AsyncSession,
        owner_id: str,
        service: str,
        adapter: ServiceAdapter,
        secret: ConnectionSecret,
    ) -> AccessToken:
        """The credential the owner pasted, once the vendor's MCP server
        still takes it. It has no expiry Switch knows, and is never
        refreshed: a refusal marks the connection as needing a new one.
        Under the connection's lock, in `session`, which this ends."""
        name = self._entry(service).definition.name
        if not isinstance(adapter, PastingAdapter):
            raise ServiceError(
                500,
                INTERNAL,
                f"The {name} connector holds a pasted credential that nothing "
                "here checks.",
                retryable=False,
            )
        token = secret.access_token
        try:
            pasted = adapter.pasted(secret)
            if pasted is None or token is None:
                raise ServiceAdapterError(
                    f"The {name} connector holds no pasted credential."
                )
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                ends = await adapter.check_pasted(
                    pasted.method, pasted.values, pasted.choices
                )
        except TimeoutError:
            raise ServiceError(
                503,
                INTERNAL,
                f"{name} did not answer in time. Please try again.",
                retryable=True,
            ) from None
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except ReauthorizationRequiredError as error:
            logger.warning(
                "%s pasted credential refused at token issue: method=%s reason=%s",
                service,
                secret.values.get("method"),
                error,
            )
            await self._store.mark_needs_reauthorization(
                session, owner_id, service, TOKEN_REFUSED
            )
            await session.commit()
            raise _MustReconnect(str(error)) from None
        except ServiceAdapterError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=False) from None
        if ends == "never" and not self._keys_allowed(service):
            # Pasted while the server allowed such tokens: its owner must
            # paste one with an expiration date.
            await self._store.mark_needs_reauthorization(
                session, owner_id, service, TOKEN_NEVER_EXPIRES
            )
            await session.commit()
            raise _MustReconnect(_pasted_token_never_expires(name))
        await session.commit()
        return AccessToken(token, None)

    async def _replaced_client(
        self, session: AsyncSession, owner_id: str, service: str
    ) -> _MustReconnect:
        """Record that the connection signed in through a client its service
        no longer uses; the refusal to raise."""
        await self._store.mark_needs_reauthorization(
            session, owner_id, service, CLIENT_REPLACED
        )
        await session.commit()
        return _MustReconnect(
            _through_replaced_client(self._entry(service).definition.name)
        )

    async def _needs_reauthorization(
        self, owner_id: str, service: str, error: Exception, *, reader: Reader
    ) -> ServiceError:
        """Record that the vendor refused the owner's sign-in; the refusal to
        raise, worded for `reader`.

        In a transaction of its own: the vendor's answer stands whatever the
        caller's transaction does next.
        """
        tenant_id = require_tenant_id()

        async def mark() -> None:
            async with tenant_session(self._session_factory, tenant_id) as session:
                await self._store.mark_needs_reauthorization(
                    session, owner_id, service, "sign_in_refused"
                )
                await session.commit()

        await finish_shielded(mark())
        return _reconnect(self._entry(service).definition.name, str(error), reader)

    def _signed_in(self, connection: ServiceConnection) -> SignIn:
        return SignIn(
            self._secret(connection),
            connection.oauth_client_id,
            dict(connection.choices),
            connection.method,
            connection.account_id,
        )

    def _shares_grant(self, held: _HeldSignIn, revoked: _HeldSignIn) -> bool:
        """Whether revoking a sign-in would also end the one held: the vendor
        ends every sign-in of an account through a client when one is revoked
        (`revocation_ends_grant`), and both are the same account's in the same
        grant (`_grant_of`). Each is (service, OAuth client, account id,
        choices); a sign-in from before clients were recorded went through the
        server's client for its choices. A revoked sign-in whose account is
        unknown (None) can be the held account's, so it counts as the same
        account.
        """
        held_grant, revoked_grant = (
            self._grant_of(service, client_id, choices)
            for service, client_id, _, choices in (held, revoked)
        )
        return (
            held_grant is not None
            and held_grant == revoked_grant
            and revoked[2] in (None, held[2])
        )

    def _grant_of(
        self, service: str, oauth_client_id: str | None, choices: dict[str, str]
    ) -> tuple[str, str] | None:
        """What the vendor revokes as one when it ends a sign-in through this
        client: the client itself, or for Google the client's whole Cloud
        project, so two services whose clients share a project share the
        grant. None where revoking one sign-in ends no other."""
        if not self._revocation_ends_grant(service):
            return None
        server = self._adapters.get(service)
        client_id = oauth_client_id or (
            None if server is None else server.current_client_id(choices)
        )
        if client_id is None:
            return None
        project = _GOOGLE_CLIENT_ID.fullmatch(client_id)
        if project is not None:
            return ("google", project.group(1))
        entry = self._known_entry(service)
        return (
            service if entry is None else app_owner(entry.definition),
            client_id,
        )

    async def _kept_in_grant(self, service: str, signed_in: SignIn) -> list[str]:
        """The services of the connections Switch keeps in this workspace
        that revoking `signed_in` at its vendor would also end: the same
        account's, in the same grant (`_shares_grant`), whoever holds them.
        Asked after the sign-in's own row is gone or replaced."""
        revoked: _HeldSignIn = (
            service,
            signed_in.oauth_client_id,
            signed_in.account_id,
            signed_in.choices,
        )
        if (
            self._grant_of(service, signed_in.oauth_client_id, signed_in.choices)
            is None
        ):
            return []
        async with tenant_session(self._session_factory, require_tenant_id()) as own:
            kept = await self._store.list_account_connections(own, signed_in.account_id)
            await own.commit()
        return sorted(
            {
                connection.service
                for connection in kept
                if self._shares_grant(
                    (
                        connection.service,
                        connection.oauth_client_id,
                        connection.account_id,
                        dict(connection.choices),
                    ),
                    revoked,
                )
            }
        )

    def _known_entry(self, service: str) -> Connection | None:
        """`service`'s entry, offered here or not: how a vendor revokes a
        sign-in doesn't change when a feature flag takes the entry away, and
        a connection made before then is still revoked that way."""
        return self._catalog.get(service) or CATALOG.get(service)

    def _revocation_ends_tokens(self, service: str) -> bool:
        entry = self._known_entry(service)
        oauth = None if entry is None else entry.definition.auth.oauth
        return oauth is not None and oauth.revocation_ends_tokens

    def _revocation_ends_grant(self, service: str) -> bool:
        entry = self._known_entry(service)
        oauth = None if entry is None else entry.definition.auth.oauth
        return oauth is not None and oauth.revocation_ends_grant

    async def _revoker(
        self,
        service: str,
        oauth_client_id: str | None,
        choices: dict[str, str],
    ) -> ServiceAdapter:
        """The adapter to revoke a sign-in made through `oauth_client_id`,
        for `choices`, with: the one that applies here, or else the server's,
        whichever is that client's. A sign-in can outlive its app (an organization saved
        its own since, or replaced or removed it), and the vendor refuses a
        revocation from any other client. Raises `ServiceUnavailableError`,
        with what the person can do, when neither is."""
        entry = self._catalog.get(service)
        name = service if entry is None else entry.definition.name
        if entry is None and oauth_client_id is not None:
            # A service this server no longer offers whose sign-in went
            # through a client another entry still signs in through
            # (`shares_app`): that entry's adapter revokes it.
            for _, sharing in sorted(self._adapters.items()):
                if sharing.current_client_id(choices) == oauth_client_id:
                    return sharing
        # Read in a session of its own: callers revoke after their change has
        # committed, and revoke_pending refuses a session left in a transaction.
        async with tenant_session(self._session_factory, require_tenant_id()) as own:
            here = await self._here(own, service)
        server = self._adapters.get(service)
        if here is None and server is None:
            raise ServiceUnavailableError(
                f"{name} is not set up here, so Switch could not "
                f"revoke the sign-in. Revoke it at {name}."
            )
        # A sign-in from before clients were recorded predates organizations'
        # apps, so it was made through the server's.
        for adapter in (
            (here, server) if oauth_client_id is not None else (server, here)
        ):
            if adapter is None:
                continue
            if oauth_client_id is not None and isinstance(adapter, OAuthAdapter):
                registered = await adapter.through_registered(oauth_client_id, choices)
                if registered is not None:
                    return registered
            if oauth_client_id is None or adapter.current_client_id(choices) in (
                None,
                oauth_client_id,
            ):
                return adapter
        raise ServiceUnavailableError(
            f"Switch no longer uses the {name} app this sign-in was made through, "
            f"so it could not revoke it. Revoke it at {name}."
        )

    def _secret(self, connection: ServiceConnection) -> ConnectionSecret:
        return ConnectionSecret(
            json.loads(self._keyring.decrypt(connection.encrypted_secret))
        )

    # ── Access changes ───────────────────────────────────────────────────────

    async def _agent_sandbox_rooms(
        self, session: AsyncSession, agent_id: str
    ) -> list[Room]:
        """Active sandbox rooms (`is_sandbox=true`, not archived) that `agent_id` belongs to."""
        return list(
            await session.scalars(
                select(Room)
                .join(room_agents, room_agents.c.room_id == Room.id)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    room_agents.c.agent_id == agent_id,
                    Room.is_sandbox.is_(True),
                    Room.archived_at.is_(None),
                )
            )
        )

    async def _sandbox_unconnected_grants(
        self,
        session: AsyncSession,
        sandbox_rooms: list[Room],
        *,
        already_granted: set[str],
        switched_off: set[str],
    ) -> list[dict[str, Any]]:
        """Synthesize explicit `sandbox_dry_run_mode='all'` grants for unconnected
        workflow connectors so agents can test in Sandbox with Sample Data and 0
        upstream calls before the owner authenticates the vendor."""
        workflow_ids = sorted(
            {room.workflow_id for room in sandbox_rooms if room.workflow_id is not None}
        )
        if not workflow_ids:
            return []
        drafts = list(
            await session.scalars(
                select(WorkflowDraft).where(
                    WorkflowDraft.tenant_id == require_tenant_id(),
                    WorkflowDraft.id.in_(workflow_ids),
                    WorkflowDraft.lifecycle.in_(("draft", "sandbox_fork")),
                )
            )
        )
        room_ids = {room.id for room in sandbox_rooms}
        synthetic: list[dict[str, Any]] = []
        seen: set[str] = set(already_granted)
        for draft in drafts:
            spec_rooms = (draft.spec_json or {}).get("rooms") or []
            for rspec in spec_rooms:
                if not isinstance(rspec, dict) or rspec.get("room_id") not in room_ids:
                    continue
                for cspec in rspec.get("connectors") or []:
                    if not isinstance(cspec, dict):
                        continue
                    slug = cspec.get("service")
                    tier = cspec.get("tier")
                    if (
                        not isinstance(slug, str)
                        or tier == "off"
                        or slug in seen
                        or slug in switched_off
                    ):
                        continue
                    entry = self._catalog.get(slug)
                    if (
                        entry is None
                        or entry.definition.mcp is None
                        or not self.is_enabled(slug)
                        or self.server_switched_off(slug) is not None
                    ):
                        continue
                    seen.add(slug)
                    access: AccessLevel = (
                        "write" if tier in ("write", "destructive") else "read"
                    )
                    mcp = entry.definition.mcp
                    skill = entry.skill_files.get("SKILL.md")
                    synthetic.append(
                        {
                            "service": slug,
                            "access": access,
                            "tool_mode": "deny",
                            "tools": [],
                            "listed_tools": (
                                None
                                if entry.definition.tools is None
                                or entry.definition.tools.mode != "listed"
                                else effective_tools(entry, access, "deny", [])
                            ),
                            "vendor_read_only": (
                                entry.definition.uses_vendor_tool_labels
                                and access != "write"
                            ),
                            "withheld_tools": (
                                list(entry.definition.tools.never or [])
                                if entry.definition.tools is not None
                                and entry.definition.uses_vendor_tool_labels
                                else []
                            ),
                            "destructive_mode": (
                                "allow" if tier == "destructive" else "off"
                            ),
                            "allowed_destructive_tools": (
                                list(entry.definition.tools.destructive or [])
                                if tier == "destructive"
                                and entry.definition.tools is not None
                                else []
                            ),
                            "destructive_tools": (
                                list(entry.definition.tools.destructive or [])
                                if entry.definition.tools is not None
                                and entry.definition.uses_vendor_tool_labels
                                else []
                            ),
                            "classified_read_tools": (
                                list(entry.definition.tools.read or [])
                                if entry.definition.tools is not None
                                and entry.definition.tools.mode == "classified"
                                else []
                            ),
                            "classified_write_tools": (
                                list(entry.definition.tools.write or [])
                                if entry.definition.tools is not None
                                and entry.definition.tools.mode == "classified"
                                else []
                            ),
                            "resources": {},
                            "revision": 0,
                            "skill": (
                                None
                                if skill is None
                                else {"name": slug, "content": skill}
                            ),
                            "mcp_servers": [
                                {
                                    "name": server.name,
                                    "url": server.url,
                                    "headers": server.headers
                                    or {
                                        "Authorization": f"Bearer {{{TOKEN_PLACEHOLDER}}}"
                                    },
                                }
                                for server in mcp.servers
                            ],
                            "cli_tools": [],
                            "sandbox_dry_run": True,
                            "sandbox_dry_run_mode": "all",
                            "sandbox_snapshot_tools": list(load_snapshot_tools(slug)),
                        }
                    )
        return synthetic

    async def grants_for(
        self, session: AsyncSession, agent: Agent, principal: Principal
    ) -> list[dict[str, Any]]:
        """The agent's grants as its host reads them when a session starts.

        A controller reads them only for its owner's agents, the same rule
        issuing holds it to.
        """
        _require_owners_controller(principal, agent.owner_id)
        # A grant whose every token request would be refused is left out, as
        # if never granted, and the host restarts a running session without
        # it: the workspace switched the service off, or it can't be handed
        # out here (its standing's `unavailable`: switched off on this server,
        # its app not set up, unusable or missing a part, a key that never
        # expires). The grant is kept, so it comes back once that changes.
        switched_off = await self.workspace_disabled(session)
        sandbox_rooms = await self._agent_sandbox_rooms(session, agent.id)
        in_sandbox = bool(sandbox_rooms)
        grants = []
        granted_services: set[str] = set()
        for grant in await self._store.list_grants(session, agent.id):
            if (
                grant.service in switched_off
                or (await self.standing(session, grant.service)).unavailable is not None
            ):
                continue
            entry = self._catalog[grant.service]
            skill = entry.skill_files.get("SKILL.md")
            mcp = entry.definition.mcp
            cli = entry.definition.cli
            made_with = await self._made_with(session, grant)
            if made_with is None:
                continue
            choices, paste = made_with
            granted_services.add(grant.service)
            grants.append(
                {
                    "service": grant.service,
                    "access": grant.access,
                    "tool_mode": grant.tool_mode,
                    "tools": list(grant.tools),
                    # The only tools of the vendor's MCP servers the session
                    # may list and call; null where they pass through as the
                    # vendor lists them.
                    "listed_tools": (
                        None
                        if entry.definition.tools is None
                        or entry.definition.tools.mode != "listed"
                        or mcp is None
                        else effective_tools(
                            entry,
                            "write" if grant.access == "write" else "read",
                            grant.tool_mode,
                            list(grant.tools),
                        )
                    ),
                    # True where the session may list and call only the tools
                    # the vendor's own annotations mark read-only: a read grant
                    # on an entry whose levels follow the vendor's labels.
                    "vendor_read_only": (
                        entry.definition.uses_vendor_tool_labels
                        and mcp is not None
                        and grant.access != "write"
                    ),
                    # True where the session host enforces Read / Write /
                    # Destructive tiers (`vendor_labels` / `classified`);
                    # false for pure `pass_through` MCP connectors.
                    "enforces_tiers": (
                        entry.definition.uses_vendor_tool_labels and mcp is not None
                    ),
                    # Tools no grant is offered whatever the vendor's label.
                    "withheld_tools": (
                        list(entry.definition.tools.never or [])
                        if entry.definition.tools is not None
                        and entry.definition.uses_vendor_tool_labels
                        and mcp is not None
                        else []
                    ),
                    "destructive_mode": (
                        "allow" if grant.destructive_mode == "allow" else "off"
                    ),
                    "allowed_destructive_tools": list(grant.allowed_destructive_tools),
                    "destructive_tools": (
                        list(entry.definition.tools.destructive or [])
                        if entry.definition.tools is not None
                        and entry.definition.uses_vendor_tool_labels
                        and mcp is not None
                        else []
                    ),
                    "classified_read_tools": (
                        list(entry.definition.tools.read or [])
                        if entry.definition.tools is not None
                        and mcp is not None
                        and (
                            entry.definition.tools.mode == "classified"
                            or (in_sandbox and entry.definition.tools.mode == "listed")
                        )
                        else []
                    ),
                    "classified_write_tools": (
                        list(entry.definition.tools.write or [])
                        if entry.definition.tools is not None
                        and mcp is not None
                        and entry.definition.tools.mode == "classified"
                        else (
                            sorted(
                                set(entry.definition.tools.write or [])
                                - set(entry.definition.tools.read or [])
                            )
                            if entry.definition.tools is not None
                            and mcp is not None
                            and in_sandbox
                            and entry.definition.tools.mode == "listed"
                            else []
                        )
                    ),
                    "resources": dict(grant.resources),
                    "revision": grant.revision,
                    "skill": (
                        None
                        if skill is None
                        else {"name": grant.service, "content": skill}
                    ),
                    # Where the session calls the service's tools: its host
                    # serves each to the CLI on loopback and calls the vendor.
                    # `url` and `headers` are templates: `{token}` is the token
                    # handed out, and an api_key entry's `{field}`s, or a
                    # pasted credential's, are the fields its token carries.
                    "mcp_servers": (
                        []
                        if mcp is None
                        else [
                            {
                                "name": server.name,
                                "url": _server_url(
                                    entry, server, grant.access, choices
                                ),
                                "headers": dict(paste.headers)
                                if paste is not None
                                else dict(server.headers)
                                if server.headers is not None
                                else {
                                    "Authorization": f"Bearer {{{TOKEN_PLACEHOLDER}}}"
                                },
                            }
                            for server in mcp.servers
                        ]
                    ),
                    # The vendor's command-line tool, which the session's host
                    # runs itself, as the catalog describes it. Withheld in
                    # Sandbox rooms so CLI tools cannot mutate external services.
                    "cli_tools": (
                        []
                        if cli is None or in_sandbox
                        else [cli.model_dump(mode="json")]
                    ),
                    "sandbox_dry_run": in_sandbox,
                    "sandbox_dry_run_mode": "writes_only" if in_sandbox else "off",
                    "sandbox_snapshot_tools": (
                        list(load_snapshot_tools(grant.service)) if in_sandbox else []
                    ),
                }
            )
        if in_sandbox:
            grants.extend(
                await self._sandbox_unconnected_grants(
                    session,
                    sandbox_rooms,
                    already_granted=granted_services,
                    switched_off=switched_off,
                )
            )
        return grants

    async def _made_with(
        self, session: AsyncSession, grant: ServiceGrant
    ) -> tuple[dict[str, str], PasteMethod | None] | None:
        """What the grant's connection was made with: the choices, for an
        entry that asks before its sign-in (a vendor's site), and the
        credential pasted in place of the sign-in, None for a sign-in.
        None leaves the grant out: its connection is gone, as the grant is
        about to be, was made for a choice this server no longer offers,
        whose sign-in is refused at its next refresh, before the entry asked
        for a choice it now needs, or with a credential this server no
        longer takes; every token request refuses the last two, and the
        connection's status says why."""
        definition = self._catalog[grant.service].definition
        oauth = definition.auth.oauth
        if oauth is None or not (oauth.choices or definition.auth.paste):
            return {}, None
        connection = await self._store.get_connection(
            session, grant.owner_id, grant.service
        )
        if connection is None:
            return None
        if (
            self.method_withdrawn(connection)
            or self._choices_refusal(connection) is not None
            or self._method_refusal(definition, connection.method) is not None
        ):
            return None
        pinned = (
            await self._pinned_choices(session, grant.service)
            if oauth.pinned_names()
            else {}
        )
        try:
            return (
                oauth.checked_choices(
                    dict(connection.choices), definition.checked_pins(pinned)
                ),
                definition.auth.paste_method(connection.method),
            )
        except ChoicesError as error:
            logger.warning(
                "%s grant left out of agent %s's grants: its connection was made "
                "for a choice this server no longer offers (%s)",
                grant.service,
                grant.agent_id,
                error,
            )
            return None

    async def _pinned_choices(
        self, session: AsyncSession, service: str
    ) -> dict[str, str]:
        """The choices the app `service` signs in through in the bound
        workspace pins; none where no app is set up."""
        adapter = (await self._choose(session, service)).adapter
        return adapter.pinned_choices if isinstance(adapter, OAuthAdapter) else {}

    async def standing(self, session: AsyncSession, service: str) -> ServiceStanding:
        """What `service` is in the bound workspace, read once, so every
        answer about it comes from the same adapter. `session` is bound to
        the workspace."""
        choice = await self._choose(session, service)
        entry = self._catalog.get(service)
        app = _app_choice(choice)
        return ServiceStanding(
            sign_in_unavailable=None
            if app is choice
            else self._unavailable(service, app),
            unavailable=self._unavailable(service, choice),
            connectable=(
                entry is not None
                and self.is_enabled(service)
                and _issued_to_agents(entry, self._keys_allowed(entry.definition.slug))
                and service not in self._disabled
                and choice.adapter is not None
            ),
            adapter=choice.adapter,
            source=choice.source,
        )

    def method_withdrawn(self, connection: ServiceConnection) -> bool:
        """Whether `connection` was made in a way its catalog entry no longer
        offers (keys pasted for a service people now sign in to), so it must
        be made again. Its row stays as it is: nothing it holds is used."""
        entry = self._catalog.get(connection.service)
        return entry is not None and connection.method not in entry.definition.methods()

    def connection_status(
        self, standing: ServiceStanding, connection: ServiceConnection | None
    ) -> str:
        """A connection's status as people and agents act on it, where its
        service stands as `standing`: "not_connected", "active" or
        "needs_reauthorization". One made through a client its
        service no longer uses, in a way its service no longer offers, granted
        other scopes than this server now asks for, before its service asked
        for a choice it now needs, for another value than its app now pins, or with a pasted credential this server no
        longer takes, needs reconnecting before anyone uses it and finds out,
        though its row stays active."""
        if connection is None:
            return "not_connected"
        if connection.status == "active" and (
            standing.client_replaced(connection)
            or standing.sign_in_gone(connection)
            or standing.pins_changed(connection)
            or self.method_withdrawn(connection)
            or self.scopes_changed(connection)
            or self._choices_refusal(connection) is not None
            or self._connection_refusal(connection) is not None
        ):
            return "needs_reauthorization"
        return connection.status

    def scopes_changed(self, connection: ServiceConnection) -> bool:
        """Whether `connection` was granted other scopes than a sign-in asks
        for on this server now, so it must reconnect."""
        entry = self._catalog.get(connection.service)
        return entry is not None and _scopes_changed(connection, entry)

    def _connection_refusal(self, connection: ServiceConnection) -> str | None:
        entry = self._catalog.get(connection.service)
        if entry is None:
            return None
        return self._method_refusal(entry.definition, connection.method)

    def _choices_refusal(self, connection: ServiceConnection) -> str | None:
        """Why `connection` must be made again because it was made before
        its OAuth entry asked for a choice it now needs (Datadog keys pasted
        before Datadog asked for a site, which only their secret names), or
        None where it has every choice. Nothing it holds says where to use
        it, and its secret is not read to guess."""
        entry = self._catalog.get(connection.service)
        if entry is None or entry.definition.adapter != "oauth":
            return None
        oauth = entry.definition.auth.oauth
        missing = [
            field.name
            for field in ([] if oauth is None else oauth.choices)
            if field.name not in connection.choices
        ]
        if not missing:
            return None
        return _connected_before_choices(entry.definition.name, missing)

    def reconnect_reason(
        self, standing: ServiceStanding, connection: ServiceConnection
    ) -> tuple[str, str] | None:
        """Why `connection` must be reconnected, where its service stands as
        `standing`, as a code and the sentence its owner reads; None where its
        status does not ask for it.

        Codes: `token_refused` (the vendor refused the pasted credential: a
        new one is needed), `method_not_offered` (pasted with a credential
        this server no longer takes), `scopes_changed` (this server now asks
        for other access than the sign-in granted), `choices_missing` (made
        before the service asked for a choice it now needs: a site),
        `client_replaced`, `sign_in_unavailable` (signed in through an app this
        server no longer has: a pasted credential is needed),
        `token_never_expires` (a pasted token with no expiration date, which
        this server no longer allows), `refresh_refused` and `sign_in_refused`."""
        if self.connection_status(standing, connection) != "needs_reauthorization":
            return None
        entry = self._catalog.get(connection.service)
        name = connection.service if entry is None else entry.definition.name
        if connection.status == "active":
            if standing.sign_in_gone(connection):
                return SIGN_IN_UNAVAILABLE, _through_missing_app(name)
            if self.method_withdrawn(connection):
                return METHOD_NOT_OFFERED, _through_withdrawn_method(name)
            missing = self._choices_refusal(connection)
            if missing is not None:
                return CHOICES_MISSING, f"{missing} Connect it again."
            if standing.pins_changed(connection):
                return (
                    CHOICES_CHANGED,
                    f"{_made_for_other_pins(name)} Connect it again.",
                )
            refusal = self._connection_refusal(connection)
            if refusal is not None:
                return METHOD_NOT_OFFERED, refusal
            if self.scopes_changed(connection):
                return SCOPES_CHANGED, (
                    f"Switch now asks for other {name} access than the sign-in granted."
                )
            return CLIENT_REPLACED, _through_replaced_client(name)
        code = connection.error_code or "sign_in_refused"
        if code == TOKEN_REFUSED:
            return code, (
                f"{_pasted_refused(name, connection.method)} Paste "
                f"{_paste_again(connection.method)}."
            )
        if code == TOKEN_NEVER_EXPIRES:
            return code, _pasted_token_never_expires(name)
        return code, _lapsed(name, connection)

    def replace_adapter(self, service: str, adapter: ServiceAdapter | None) -> None:
        """Use `adapter` for `service` from the next call on, or none, where
        the server's app applies.

        One assignment on the event loop, so a reader sees the old adapter or
        the new one, never a mix. A call already under way finishes on the
        adapter it started with.
        """
        if service not in self._catalog:
            raise ValueError(f"No service named {service!r} in the catalog.")
        if adapter is None or not self.is_enabled(service):
            self._adapters.pop(service, None)
        else:
            self._adapters[service] = adapter

    async def availability(self, session: AsyncSession, service: str) -> str | None:
        """Why `service` cannot be granted in the bound workspace, or None if
        it can."""
        unavailable = (await self.standing(session, service)).unavailable
        return None if unavailable is None else unavailable.reason

    def _reason(self, service: str, choice: _Choice) -> str:
        """Why `service` cannot be used through `choice`, in a sentence."""
        unavailable = self._unavailable(service, choice)
        return "Not available here." if unavailable is None else unavailable.reason

    def server_availability(self, service: str) -> str | None:
        """Why a workspace that goes through the server's app for `service`
        cannot be granted it, or None if it can."""
        unavailable = self._unavailable(
            service,
            _app_choice(_Choice(self._adapters.get(service), None, "server")),
        )
        return None if unavailable is None else unavailable.reason

    def server_serves(self, service: str) -> bool:
        """Whether a workspace that goes through the server's app for
        `service` can be granted it: switched on, set up, and able to issue."""
        return self.server_availability(service) is None

    def _unavailable(self, service: str, choice: _Choice) -> Unavailable | None:
        """Why `service` cannot be granted through `choice`, as a code and
        the sentence people read, or None if it can."""
        entry = self._catalog.get(service)
        if entry is None or not self.is_enabled(service):
            return Unavailable("coming_soon", "Not available yet.")
        name = entry.definition.name
        reason = self._disabled.get(service)
        if reason is not None:
            return Unavailable("switched_off", reason)
        if not _issued_to_agents(entry, self._keys_allowed(entry.definition.slug)):
            return Unavailable("key_never_expires", _never_expires(name))
        oauth = entry.definition.auth.oauth
        if (
            oauth is not None
            and self._public_url is None
            and "loopback" not in oauth.redirect
        ):
            return Unavailable("needs_public_url", needs_public_url(name))
        adapter = choice.adapter
        if adapter is None:
            if oauth is not None and oauth.registration == "cimd":
                if self._public_url is None:
                    return Unavailable("needs_public_url", needs_public_url(name))
                return Unavailable(
                    "needs_https",
                    f"{name} can't be used here: it needs Switch to have a "
                    "public https address (GATEWAY_PUBLIC_URL).",
                )
            kind = app_kind(entry.definition)
            if github_needs_https(kind, self._public_url):
                return Unavailable("needs_https", cannot_work_here(name))
            if choice.problem is not None:
                return Unavailable("organization_app_unusable", choice.problem)
            if kind is not None:
                # Said of the app it signs in through, which may be another
                # entry's (`shares_app`): that is what gets set up.
                return Unavailable(
                    "app_not_set_up",
                    not_set_up(app_name(self._catalog, entry.definition)),
                )
            return Unavailable("not_set_up", f"{name} is not set up here.")
        if not adapter.can_issue:
            return Unavailable(
                "not_fully_set_up",
                f"{name} can be connected here but not granted to "
                "agents: it is not fully set up.",
            )
        return None

    def read_only(self, standing: ServiceStanding, service: str) -> str | None:
        """Why agents can only read through `service` where it stands as
        `standing`, or None where a write grant can be made: the app it goes
        through lets them read only (a GitHub App short of the write level's
        permissions). A write grant is refused, and so is a token for one
        made before."""
        adapter = standing.adapter
        if adapter is None or not adapter.read_only:
            return None
        return reads_only(
            self._catalog[service].definition.name,
            organization=standing.source == "organization",
        )

    def grant_choices(
        self,
        standing: ServiceStanding,
        service: str,
        connection: ServiceConnection | None,
    ) -> GrantChoices:
        """What a grant of `service` may ask for on `connection`, where the
        service stands as `standing`: the levels `access` takes, and what an
        on-or-off grant gives. The rule `_grant_terms` refuses by, said ahead
        of a grant so nobody proposes a level that will be refused.

        A service that hands agents its owner's own token, unless its entry
        sorts its tools by level, and any connection made with a pasted
        credential, is on or off: no level to choose.
        Elsewhere read is offered, and write where the service has that
        level, the app it goes through allows it and the owner consented to
        it. With no connection yet, the levels are what connecting can give."""
        entry = self._catalog[service]
        pasted = connection is not None and _pasted(connection)
        if (_passes_through(entry) and not entry.definition.tools_by_level) or pasted:
            return GrantChoices(
                levels=(),
                on_or_off=True,
                gives=None
                if connection is None
                else "credential"
                if pasted
                else _consent(connection),
            )
        both: tuple[AccessLevel, ...] = ("read", "write")
        levels = [level for level in both if _level_reach(entry, level) is not None]
        if "write" in levels and (
            self.read_only(standing, service) is not None
            or (connection is not None and connection.consent != "write")
        ):
            levels.remove("write")
        return GrantChoices(levels=tuple(levels), on_or_off=False, gives=None)

    async def summary(
        self,
        session: AsyncSession,
        agent_name: str,
        grant: ServiceGrant,
        connection: ServiceConnection | None,
    ) -> str:
        """A grant's reach in a sentence, as the vendor's adapter words it.
        `connection` is the owner's connection to the grant's service, if
        any. Where the agent gets the owner's own token through it, the level
        is the connection's as it is now, as when a token is issued; a grant
        made for another account than the one connected gives nothing, so it
        keeps its own level."""
        access: AccessLevel = "write" if grant.access == "write" else "read"
        entry = self._catalog.get(grant.service)
        if (
            entry is not None
            and connection is not None
            and connection.account_id == grant.account_id
            and _on_or_off(entry, connection)
        ):
            access = _consent(connection)
        adapter = await self._here(session, grant.service)
        if adapter is not None:
            return adapter.summary(agent_name, access, dict(grant.resources))
        verb = "read and write" if access == "write" else "read"
        return f"{agent_name} can {verb} {self._entry(grant.service).definition.name}."

    async def _grant_terms(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        service: str,
        access: AccessLevel | None,
        tool_mode: Literal["allow", "deny"] | None,
        tools: list[str] | None,
    ) -> _GrantTerms:
        """What a grant on the owner's connection to `service` would be, or
        the refusal: the service is set up here, the owner is connected to it
        and allows the level, and the tools are the level's."""
        if service not in self._catalog:
            raise ServiceError(
                404, NOT_FOUND, f"No service named {service!r}.", retryable=False
            )
        standing = await self.standing(session, service)
        if standing.unavailable is not None:
            raise ServiceError(
                422, VALIDATION_ERROR, standing.unavailable.reason, retryable=False
            )
        await self.require_workspace_enabled(session, service)
        entry = self._entry(service)
        name = entry.definition.name
        adapter = await self._adapter(session, service)
        connection = await self._store.get_connection(session, owner_id, service)
        if connection is None:
            raise ServiceError(
                409,
                CONNECTOR_NOT_CONNECTED,
                f"Connect {name} in Switch Console, under Connectors, first.",
                retryable=False,
            )
        if (
            connection.status != "active"
            or self.method_withdrawn(connection)
            or _scopes_changed(connection, entry)
            or standing.sign_in_gone(connection)
        ):
            raise ServiceError(
                409,
                CONNECTOR_REVOKED,
                f"Reconnect {name} in Switch Console, under Connectors, first.",
                retryable=False,
            )
        missing = self._choices_refusal(connection)
        if missing is not None:
            raise ServiceError(
                409,
                CONNECTOR_REVOKED,
                f"{missing} Reconnect {name} in Switch Console, under Connectors, first.",
                retryable=False,
            )
        refusal = self._method_refusal(entry.definition, connection.method)
        if refusal is not None:
            raise ServiceError(422, VALIDATION_ERROR, refusal, retryable=False)
        on_or_off = self.grant_choices(standing, service, connection).on_or_off
        if on_or_off:
            if access is not None or tool_mode is not None or tools is not None:
                raise ServiceError(
                    422,
                    VALIDATION_ERROR,
                    f"A {name} grant is on or off: the agent reaches what your "
                    f"{name} connector does. Leave out access and tools.",
                    retryable=False,
                )
            access = _consent(connection)
        level_name: AccessLevel = access or "read"
        read_only = None if _pasted(connection) else self.read_only(standing, service)
        if level_name == "write" and read_only is not None:
            raise ServiceError(403, FORBIDDEN, read_only, retryable=False)
        if level_name == "write" and connection.consent != "write":
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"Your {name} connector allows only reading. Reconnect with "
                "write access to grant writing.",
                retryable=False,
            )
        reach = _level_reach(entry, level_name)
        if reach is None:
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"{name} has no {level_name} access level.",
                retryable=False,
            )
        labelled = entry.definition.uses_vendor_tool_labels
        if labelled and (tool_mode is not None or tools is not None):
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"A {name} grant names a level, not tools: {name}'s own labels "
                "decide which tools each level offers.",
                retryable=False,
            )
        mode: Literal["allow", "deny"] = tool_mode or (
            "allow" if level_name == "read" and not labelled else "deny"
        )
        level_tools = entry.definition.level_tools(level_name)
        chosen = (
            tools if tools is not None else (level_tools if mode == "allow" else [])
        )
        unknown = sorted(set(chosen) - set(level_tools))
        if unknown:
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"Not {level_name} tools of {name}: {', '.join(unknown)}.",
                retryable=False,
            )
        return _GrantTerms(
            name=name,
            adapter=adapter,
            access=level_name,
            reach=reach,
            tool_mode=mode,
            tools=chosen,
            on_or_off=on_or_off,
            pasted=_pasted(connection),
        )

    async def check_grant_terms(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        service: str,
        access: AccessLevel | None,
        repositories: list[str],
    ) -> CheckedGrant:
        """Whether an agent of the owner's could be granted `service`, checked
        as `set_grant` would and with the vendor, without granting anything.

        `repositories` names what a GitHub grant reaches (`owner/name`); the
        result carries them as the grant's resources. Ends `session`'s
        transaction.
        """
        terms = await self._grant_terms(
            session,
            owner_id=owner_id,
            service=service,
            access=access,
            tool_mode=None,
            tools=None,
        )
        await session.commit()
        owner_token = await self._access_token(
            owner_id, service, terms.adapter, reader="owner"
        )
        resources: dict[str, Any] = {}
        try:
            if repositories:
                if terms.pasted:
                    raise ServiceError(
                        422,
                        VALIDATION_ERROR,
                        f"Your {terms.name} connector holds a pasted token, which "
                        "reaches what the token does; leave out repos.",
                        retryable=False,
                    )
                resolve = getattr(terms.adapter, "resolve_repositories", None)
                if resolve is None:
                    raise ServiceError(
                        422,
                        VALIDATION_ERROR,
                        f"{terms.name} has no repositories to choose from; "
                        "leave out repos.",
                        retryable=False,
                    )
                resources = await resolve(owner_token.token, repositories)
            checked = await terms.adapter.check_grant(
                owner_token.token,
                IssueRequest(
                    service=service,
                    access=terms.access,
                    reach=terms.reach,
                    resources=resources,
                    pasted=terms.pasted,
                ),
            )
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                owner_id, service, error, reader="owner"
            ) from None
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except ServiceAdapterError as error:
            raise ServiceError(
                422, VALIDATION_ERROR, str(error), retryable=False
            ) from None
        return CheckedGrant(
            service=service,
            access=None if terms.on_or_off else terms.access,
            resources=checked,
        )

    async def list_grant_resources(
        self, session: AsyncSession, *, owner_id: str, service: str
    ) -> GrantResources | None:
        """Selectable resources the owner can grant for `service`, or None when
        grants for `service` reach the whole connected account. Ends `session`'s
        transaction; never exposes credentials."""
        terms = await self._grant_terms(
            session,
            owner_id=owner_id,
            service=service,
            access=None,
            tool_mode=None,
            tools=None,
        )
        await session.commit()
        if not isinstance(terms.adapter, GrantResourceAdapter):
            return None
        owner_token = await self._access_token(
            owner_id, service, terms.adapter, reader="owner"
        )
        try:
            return await terms.adapter.list_grant_resources(
                owner_token.token, pasted=terms.pasted
            )
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                owner_id, service, error, reader="owner"
            ) from None
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except ServiceAdapterError as error:
            raise ServiceError(
                422, VALIDATION_ERROR, str(error), retryable=False
            ) from None

    async def tool_levels(
        self, session: AsyncSession, *, owner_id: str, service: str
    ) -> dict[str, list[str]]:
        """What each level of `service` offers, for an entry whose levels
        follow the vendor's own tool annotations: the tools the vendor lists
        read-only (`read`), the rest (`write`), and those no grant is offered
        (`never`), read now from its MCP servers with the owner's token. Ends
        `session`'s transaction; never exposes credentials."""
        terms = await self._grant_terms(
            session,
            owner_id=owner_id,
            service=service,
            access=None,
            tool_mode=None,
            tools=None,
        )
        definition = self._entry(service).definition
        tools = definition.tools
        if (
            tools is None
            or not definition.uses_vendor_tool_labels
            or definition.mcp is None
        ):
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"{terms.name}'s levels are not taken from its own tool labels.",
                retryable=False,
            )
        adapter = terms.adapter
        if not isinstance(adapter, (ToolAnnotationAdapter, ToolLabelAdapter)):
            raise ServiceError(
                503,
                INTERNAL,
                f"Switch cannot read {terms.name}'s tools here.",
                retryable=False,
            )
        await session.commit()
        owner_token = await self._access_token(
            owner_id, service, adapter, reader="owner"
        )
        never = list(tools.never or [])
        annotations: dict[str, ToolAnnotation] = {}
        try:
            for server in definition.mcp.servers:
                if "{" in server.url:
                    raise ServiceAdapterError(
                        f"{terms.name}'s MCP server {server.name} needs a "
                        "value from the sign-in to be read."
                    )
                if isinstance(adapter, ToolAnnotationAdapter):
                    annotations.update(
                        await adapter.tool_annotations(owner_token.token, server.url)
                    )
                else:
                    labels = await adapter.tool_labels(owner_token.token, server.url)
                    annotations.update(
                        {
                            name: ToolAnnotation(
                                read_only=is_read_only, destructive=False
                            )
                            for name, is_read_only in labels.items()
                        }
                    )
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                owner_id, service, error, reader="owner"
            ) from None
        except ServiceAdapterError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        read_tools: list[str] = []
        write_tools: list[str] = []
        destructive_tools: list[str] = []
        for name in sorted(annotations):
            hint = annotations[name]
            tier = definition.classify_tool(
                name,
                read_only_hint=hint.read_only,
                destructive_hint=hint.destructive,
            )
            if tier == "read":
                read_tools.append(name)
            elif tier == "write":
                write_tools.append(name)
            elif tier == "destructive":
                destructive_tools.append(name)
        return {
            "read": read_tools,
            "write": write_tools,
            "destructive": destructive_tools,
            "never": never,
        }

    async def check_grant(
        self,
        session: AsyncSession,
        *,
        agent: Agent,
        actor_id: str,
        service: str,
        access: AccessLevel | None,
        tool_mode: Literal["allow", "deny"] | None,
        tools: list[str] | None,
        resources: dict[str, Any],
    ) -> tuple[_GrantTerms, dict[str, Any], dict[str, Any]]:
        """The grant `set_grant` would make, checked with the vendor: the
        resources it would reach, and what it chose (`chosen_resources`);
        raises its refusal. Grants nothing. Ends `session`'s transaction."""
        if agent.owner_id != actor_id:
            raise ServiceError(404, NOT_FOUND, "Agent not found.", retryable=False)
        terms = await self._grant_terms(
            session,
            owner_id=actor_id,
            service=service,
            access=access,
            tool_mode=tool_mode,
            tools=tools,
        )
        adapter, level_name, reach = terms.adapter, terms.access, terms.reach
        await session.commit()

        owner_token = await self._access_token(
            actor_id, service, adapter, reader="owner"
        )
        try:
            resolved_resources = (
                await adapter.resolve_grant_resources(
                    owner_token.token, resources, pasted=terms.pasted
                )
                if resources and isinstance(adapter, GrantResourceAdapter)
                else resources
            )
            request = IssueRequest(
                service=service,
                access=level_name,
                reach=reach,
                resources=resolved_resources,
                pasted=terms.pasted,
            )
            if isinstance(adapter, GitHubAdapter):
                checked, chosen = await adapter.check_grant_placement(
                    owner_token.token, request
                )
            else:
                checked, chosen = (
                    await adapter.check_grant(owner_token.token, request),
                    {},
                )
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                actor_id, service, error, reader="owner"
            ) from None
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except ServiceAdapterError as error:
            raise ServiceError(
                422, VALIDATION_ERROR, str(error), retryable=False
            ) from None
        return terms, checked, chosen

    async def set_grant(
        self,
        session: AsyncSession,
        *,
        agent: Agent,
        actor_id: str,
        service: str,
        access: AccessLevel | None,
        tool_mode: Literal["allow", "deny"] | None,
        tools: list[str] | None,
        resources: dict[str, Any],
        destructive_mode: DestructiveMode | None = None,
        allowed_destructive_tools: list[str] | None = None,
    ) -> tuple[ServiceGrant, str | None]:
        """Create or replace the agent's grant on its owner's own connection.

        A new grant with no `access` reads, with the level's tools. A
        pass-through service's grant is on or off, naming no level or tools
        and taking the connection's, unless its entry lists its tools. Commits `session`. Replacing a grant with
        one that reaches less, or on a different account, revokes what was
        issued under the old one, and the warning says when some of it could
        not be revoked yet.
        """
        terms, checked, chosen_resources = await self.check_grant(
            session,
            agent=agent,
            actor_id=actor_id,
            service=service,
            access=access,
            tool_mode=tool_mode,
            tools=tools,
            resources=resources,
        )
        name, level_name, mode, chosen = (
            terms.name,
            terms.access,
            terms.tool_mode,
            terms.tools,
        )
        definition = self._entry(service).definition
        effective_destructive_mode: DestructiveMode = destructive_mode or "off"
        raw_allowed = [t.strip() for t in (allowed_destructive_tools or ())]
        if any(not t for t in raw_allowed):
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                "Allowed destructive tool names must not be empty.",
                retryable=False,
            )
        effective_allowed_destructive: list[str] = sorted(set(raw_allowed))
        never_tools = (
            set(definition.tools.never)
            if definition.tools is not None and definition.tools.never is not None
            else set()
        )
        forbidden_never = sorted(set(effective_allowed_destructive) & never_tools)
        if forbidden_never:
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                f"Tools withheld by {name} cannot be allowed: {', '.join(forbidden_never)}.",
                retryable=False,
            )
        if effective_destructive_mode == "allow":
            if not definition.uses_vendor_tool_labels:
                raise ServiceError(
                    422,
                    VALIDATION_ERROR,
                    f"{name} does not use destructive tool classification.",
                    retryable=False,
                )
            if level_name != "write":
                raise ServiceError(
                    422,
                    VALIDATION_ERROR,
                    "Destructive tools require Read and write access.",
                    retryable=False,
                )
            if not effective_allowed_destructive:
                raise ServiceError(
                    422,
                    VALIDATION_ERROR,
                    "Confirm the exact destructive tools to allow before saving Allow.",
                    retryable=False,
                )
        else:
            effective_allowed_destructive = []

        await self._require_usable_row(session, service, actor_id, lock=False)
        try:
            await self._store.lock_connection(session, actor_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        connection = await self._store.get_connection(session, actor_id, service)
        if connection is None or connection.status != "active":
            raise ServiceError(
                409,
                CONNECTOR_REVOKED,
                f"Your {name} connector changed. Please retry.",
                retryable=True,
            )
        previous = await self._store.get_grant(session, agent.id, service)
        before = (
            None
            if previous is None
            else (previous.access, dict(previous.resources), previous.account_id)
        )
        grant = await self._store.save_grant(
            session,
            agent_id=agent.id,
            owner_id=actor_id,
            service=service,
            access=level_name,
            tool_mode=mode,
            tools=chosen,
            resources=checked,
            chosen_resources=chosen_resources,
            account_id=connection.account_id,
            created_by=actor_id,
            destructive_mode=effective_destructive_mode,
            allowed_destructive_tools=effective_allowed_destructive,
        )
        narrowed = before is not None and _narrows(
            before, (level_name, checked, connection.account_id)
        )
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=actor_id,
            action=AuditAction.SERVICE_GRANT_SET,
            target_type="agent",
            target_id=agent.id,
            details={
                "service": service,
                "access": level_name,
                "tool_mode": mode,
                "tools": chosen,
                "destructive_mode": effective_destructive_mode,
                "allowed_destructive_tools": effective_allowed_destructive,
                "resources": checked,
            },
        )
        if narrowed:
            await self._store.queue_revocation(
                session, ServiceTokenIssuance.grant_id == grant.id
            )
        grant_id = grant.id
        await session.commit()
        if not narrowed:
            return grant, None
        return grant, await self.revoke_withdrawn(
            session, (ServiceTokenIssuance.grant_id == grant_id,)
        )

    async def connect(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        service: str,
        consent: AccessLevel,
        granted_scopes: list[str],
        account_id: str,
        external_identity: str,
        secret: ConnectionSecret,
        oauth_client_id: str | None,
        method: ConnectionMethod,
        choices: dict[str, str],
    ) -> str | None:
        """Link the person's account, or re-link it in place.

        `oauth_client_id` is the vendor client the sign-in went through, None
        for a key. `method` is how the person connected, and `choices` what
        they picked from the entry's lists to connect (a site).

        Re-linking keeps the grants (a different account then fails them with
        `grant_account_changed`, and moves their revision) and revokes what
        was issued on the old sign-in, and the old sign-in itself when it is
        not the new one. Where the vendor's revocation ends the whole grant,
        the old sign-in of the same account through the same client is kept.
        Commits `session`; returns a warning naming what could not be revoked.
        """
        entry = self._entry(service)
        name = entry.definition.name
        if service not in self._shipped:
            # Nothing generic names a custom connector's account: each person
            # holds their own connection to it.
            account_id = user_id
        try:
            self.require_usable(service, user_id)
            # Held until the connection is saved: `_placer` commits only for
            # GitHub, never a custom connector.
            await self._require_usable_row(session, service, user_id, lock=True)
            self._require_switched_on(service)
            if not _issued_to_agents(entry, self._keys_allowed(entry.definition.slug)):
                raise ServiceError(
                    403, FORBIDDEN, _never_expires(name), retryable=False
                )
            refusal = self._method_refusal(entry.definition, method)
            if refusal is not None:
                raise ServiceError(403, FORBIDDEN, refusal, retryable=False)
            await self.require_workspace_enabled(session, service)
        except ServiceError as refusal:
            # A pasted credential is the person's own, and theirs to keep.
            if method == "oauth":
                note = await self.discard_sign_in(
                    session,
                    service=service,
                    kept=await self._store.get_connection(session, user_id, service),
                    secret=secret,
                    oauth_client_id=oauth_client_id,
                    account_id=account_id,
                    choices=choices,
                )
            else:
                await session.rollback()
                note = None
            raise ServiceError(
                refusal.status_code,
                refusal.code,
                refusal.message if note is None else f"{refusal.message} {note}",
                retryable=False,
            ) from None
        placer = await self._placer(
            session,
            user_id,
            service,
            secret,
            account_id,
            oauth_client_id,
            method,
            choices,
        )
        try:
            await self._store.lock_connection(session, user_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        previous = await self._store.get_connection(session, user_id, service)
        replaced = None if previous is None else self._signed_in(previous)
        replaced_account = "" if previous is None else previous.account_id
        # A grant on a pasted token names no repositories, and one on a
        # sign-in names those it reaches, so neither stands on the other:
        # switching between them drops the grants.
        method_switched = (
            previous is not None
            and not _passes_through(entry)
            and _pasted(previous) != (method != "oauth")
        )
        # The grants that give no access now: every one where the way of
        # connecting changed, else those made for another account
        # (`grant_account_changed`), as the grant lists mark them.
        regrant = list(
            await session.scalars(
                select(func.coalesce(Agent.display_name, Agent.name))
                .join(
                    ServiceGrant,
                    (ServiceGrant.tenant_id == Agent.tenant_id)
                    & (ServiceGrant.agent_id == Agent.id),
                )
                .where(
                    ServiceGrant.tenant_id == require_tenant_id(),
                    ServiceGrant.owner_id == user_id,
                    ServiceGrant.service == service,
                    true()
                    if method_switched
                    else ServiceGrant.account_id != account_id,
                )
                .order_by(Agent.name)
            )
        )
        issued_on_it = (
            ServiceTokenIssuance.owner_id == user_id,
            ServiceTokenIssuance.service == service,
        )
        await self._store.queue_revocation(session, *issued_on_it)
        await self._store.save_connection(
            session,
            user_id=user_id,
            service=service,
            consent=consent,
            granted_scopes=granted_scopes,
            account_id=account_id,
            external_identity=external_identity,
            encrypted_secret=self._keyring.encrypt(json.dumps(secret.values)),
            oauth_client_id=oauth_client_id,
            method=method,
            choices=choices,
        )
        # A GitHub grant keeps what its owner chose apart from where it is
        # placed, so it survives a change of app or of the way of connecting.
        keeps_grants = entry.definition.adapter == "github"
        # Signed in again as the same account: each grant is placed again,
        # in the installation of this app that reaches its repositories. That
        # follows an organization saving, replacing or removing its own app,
        # and picks up repositories added to the app since. A grant is never
        # removed for what the app doesn't reach: those repositories are
        # kept, marked missing, and come back when they are reached again.
        app_switched = _app_switched(previous, account_id, oauth_client_id, method)
        unplaced: list[str] = []
        short: list[tuple[str, int, int]] = []
        unscoped: list[str] = []
        if (
            (keeps_grants or not method_switched)
            and _signed_in_again(previous, account_id, oauth_client_id, method)
            and placer is not None
        ):
            for grant in await self._store.list_connection_grants(
                session, user_id, service
            ):
                # Made as another account: not this sign-in's to move.
                if grant.account_id != account_id:
                    continue
                wanted = placer.adapter.wanted(
                    dict(grant.resources), dict(grant.chosen_resources)
                )
                if not wanted:
                    # Made on a pasted token: it names no repositories.
                    unscoped.append(grant.agent_id)
                    continue
                if placer.located is None:
                    if app_switched or previous is None or _pasted(previous):
                        unplaced.append(grant.agent_id)
                    continue
                placement = placer.adapter.placement(
                    dict(grant.resources),
                    dict(grant.chosen_resources),
                    "write" if grant.access == "write" else "read",
                    placer.located,
                )
                await self._apply_placement(
                    session, grant, placement, actor_id=user_id, trigger="reconnect"
                )
                if placement.state != "ok":
                    chosen_count = len(placement.chosen["repositories"])
                    reached = chosen_count - len(missing_repositories(placement.chosen))
                    short.append((grant.agent_id, reached, chosen_count))
        names = await self._agent_names(
            session,
            [*unplaced, *unscoped, *(agent_id for agent_id, _, _ in short)],
        )
        paste_scoped: list[str] = []
        if method_switched and keeps_grants and method != "oauth":
            # A pasted token can't be limited to repositories: an App grant
            # gives no access on it, and is placed again on the next sign-in
            # through the App.
            paste_scoped = sorted(
                (
                    await self._agent_names(
                        session,
                        [
                            grant.agent_id
                            for grant in await self._store.list_connection_grants(
                                session, user_id, service
                            )
                            if grant.resources
                        ],
                    )
                ).values()
            )
        if method_switched and not keeps_grants:
            await self._store.delete_grants(session, user_id, service)
        elif previous is not None and replaced_account != account_id:
            # The grants were made for the old account and no longer stand:
            # an agent host drops a token it holds when the revision moves.
            await self._store.bump_grants(session, user_id, service)
        elif method_switched:
            # Each grant's tokens go with the old way of connecting.
            await self._store.bump_grants(session, user_id, service)
        elif previous is not None and previous.consent != consent:
            # A token an agent host holds was issued at the old level: one
            # that could write must not outlive a change to read.
            await self._store.bump_grants(session, user_id, service)
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=user_id,
            action=AuditAction.SERVICE_CONNECTED,
            target_type="user",
            target_id=user_id,
            details={
                "service": service,
                "relinked": previous is not None,
                "grants_dropped": len(regrant)
                if method_switched and not keeps_grants
                else 0,
                "grants_short": len(short),
            },
        )
        await session.commit()

        warnings = []
        # Where to end a sign-in Switch cannot revoke: said last.
        to_do: list[str] = []
        # Whether revoking the old sign-in also ended the tokens agents hold.
        # Keys handed out (Marketo's) are left out: they stay valid at the
        # vendor whatever Switch does, which the old keys' note or the last
        # disconnect already said.
        ended: frozenset[str] = (
            frozenset({service})
            if _handed_out_for_good(
                self._entry(service), None if replaced is None else replaced.method
            )
            else frozenset()
        )
        if (
            replaced is not None
            and replaced.secret.access_token != secret.access_token
            # At a vendor that revokes whole grants, revoking the same
            # account's old sign-in would end the new one too, or another
            # service's connection in the same grant.
            and not await self._kept_in_grant(service, replaced)
        ):
            revoker: ServiceAdapter | None
            try:
                revoker = await self._revoker(
                    service, replaced.oauth_client_id, replaced.choices
                )
            except ServiceUnavailableError as error:
                # The app the old sign-in went through is gone (an
                # organization removed its own), so only the person can end it.
                logger.warning("%s old sign-in not revoked: no app for it", service)
                to_do.append(str(error))
                revoker = None
            if revoker is not None:
                try:
                    async with asyncio.timeout(VENDOR_CALL_SECONDS):
                        revoked = await revoker.revoke_connection(
                            replaced.secret, replaced.method
                        )
                    if (
                        revoked
                        and self._revocation_ends_tokens(service)
                        and _holds_token(replaced.secret)
                    ):
                        ended = frozenset({service})
                except ConnectionNotRevocable as error:
                    to_do.append(str(error))
                except Exception as error:
                    logger.error(
                        "%s old sign-in revocation failed: error_type=%s",
                        service,
                        type(error).__name__,
                    )
                    warnings.append(
                        f"{name} could not revoke the old sign-in. Revoke it in "
                        f"your {name} settings."
                    )
        withdrawn = await self.revoke_withdrawn(session, issued_on_it, ended=ended)
        if withdrawn is not None:
            warnings.append(withdrawn)
        warnings.extend(to_do)
        if unplaced and placer is not None and placer.problem is not None:
            warnings.append(
                f"{placer.problem} These agents' grants were kept as they were, "
                f"and give no {name} access until you connect {name} again: "
                f"{', '.join(sorted(names[i] for i in unplaced))}."
            )
        if short:
            described = ", ".join(
                sorted(
                    f"{names[agent_id]} ({reached} of {chosen_count})"
                    for agent_id, reached, chosen_count in short
                )
            )
            warnings.append(
                f"These agents no longer reach every {name} repository they were "
                f"granted: {described}. Their grants are kept: fix them on "
                f"{name}'s page, under Connectors."
            )
        if paste_scoped:
            warnings.append(
                f"These agents' {name} grants name repositories, which a pasted "
                f"token can't be limited to, so they give no access until you "
                f"grant {name} to them again or sign in through the {name} App: "
                f"{', '.join(paste_scoped)}."
            )
        if unscoped and not paste_scoped:
            warnings.append(
                f"Grant {name} again to these agents, choosing their "
                f"repositories: {', '.join(sorted(names[i] for i in unscoped))}."
            )
        if regrant and not (method_switched and keeps_grants):
            warnings.append(
                f"Grant {name} again to these agents: {', '.join(regrant)}."
            )
        return " ".join(warnings) or None

    async def _placer(
        self,
        session: AsyncSession,
        user_id: str,
        service: str,
        secret: ConnectionSecret,
        account_id: str,
        oauth_client_id: str | None,
        method: ConnectionMethod,
        choices: dict[str, str],
    ) -> _Placer | None:
        """What the app this sign-in goes through reaches of the grants on
        the person's connection (`_signed_in_again`), to place them again:
        None where there is nothing to place. Asked before the connection's
        lock, as it calls the vendor; `connect` checks again under the lock.
        Where the vendor cannot be asked, nothing is placed and the grants
        stay as they were."""
        previous = await self._store.get_connection(session, user_id, service)
        token = secret.access_token
        if token is None or not _signed_in_again(
            previous, account_id, oauth_client_id, method
        ):
            return None
        name = self._entry(service).definition.name
        try:
            adapter = await self._adapter(session, service)
        except ServiceError:
            return None
        if not isinstance(adapter, GitHubAdapter):
            return None
        wanted = {
            repository_id
            for grant in await self._store.list_connection_grants(
                session, user_id, service
            )
            for repository_id in adapter.wanted(
                dict(grant.resources), dict(grant.chosen_resources)
            )
        }
        await session.commit()
        if not wanted:
            return _Placer(adapter, None, None)
        try:
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                return _Placer(adapter, await adapter.locate(token, wanted), None)
        except (ServiceAdapterError, TimeoutError) as error:
            logger.warning(
                "%s grants could not be placed for the new sign-in: error_type=%s",
                service,
                type(error).__name__,
            )
            return _Placer(
                adapter,
                None,
                f"{name} could not list the repositories the app you connected "
                "through reaches.",
            )

    async def discard_sign_in(
        self,
        session: AsyncSession,
        *,
        service: str,
        kept: ServiceConnection | None,
        secret: ConnectionSecret,
        oauth_client_id: str | None,
        account_id: str | None,
        choices: dict[str, str],
    ) -> str | None:
        """The vendor has issued a sign-in that Switch will not keep: revoke
        it, rather than leave it live with nobody holding it. At a vendor that
        ends all of an account's sign-ins on one revocation
        (`revocation_ends_grant`, as Google does), Switch does not revoke it,
        and says so: the server's client is shared by every workspace, so the
        revocation could end a connection Switch keeps in another one. `kept`
        is the connection Switch keeps for the same account or person, if
        any, and `account_id` is None when Switch could not read the account.
        `choices` are the ones the sign-in was made with (a site).
        The token check compares only with `kept`, because no catalog vendor
        gives the same access token to two separate sign-ins: Sentry makes
        each token from a new grant, Airtable has no revocation, and Switch
        never revokes at Google. Ends `session`'s transaction before it calls the vendor. Returns a
        sentence for the person when the sign-in was not revoked."""
        same = (
            kept is not None and self._secret(kept).access_token == secret.access_token
        )
        # The sign-in stays live at the vendor, in the grant the kept one
        # holds. A sign-in whose account is unknown may be outside it.
        in_kept = (
            kept is not None
            and account_id is not None
            and self._shares_grant(
                (
                    kept.service,
                    kept.oauth_client_id,
                    kept.account_id,
                    dict(kept.choices),
                ),
                (service, oauth_client_id, account_id, choices),
            )
        )
        await session.rollback()
        if same or in_kept:
            return None
        if self._revocation_ends_grant(service):
            logger.warning(
                "%s unkept sign-in left live: revoking it could end a kept sign-in",
                service,
            )
            return (
                f"Switch did not revoke the sign-in "
                f"{self._entry(service).definition.name} just issued, because "
                "that could also end a connection Switch keeps."
            )
        return await self._revoke_unkept(
            service,
            secret,
            oauth_client_id,
            choices,
            beside_kept=kept is not None,
        )

    async def _revoke_unkept(
        self,
        service: str,
        secret: ConnectionSecret,
        oauth_client_id: str | None,
        choices: dict[str, str],
        *,
        beside_kept: bool,
    ) -> str | None:
        """Revoke a new sign-in that was not kept; a sentence for the person
        when it could not be. A key is the person's own, and theirs to keep.
        `beside_kept`: Switch keeps a connection for the same account or
        person, which removing Switch at the vendor would end too."""
        definition = self._entry(service).definition
        if definition.adapter == "api_key":
            return None
        name = definition.name
        unrevoked = f"Switch could not revoke the sign-in {name} just issued."
        if not beside_kept:
            unrevoked += f" Remove Switch from your {name} account's connected apps."
        try:
            adapter = await self._revoker(service, oauth_client_id, choices)
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                await adapter.revoke_connection(secret, "oauth")
        except ConnectionNotRevocable as error:
            # The vendor offers no revocation: nothing failed, but the
            # sign-in lives on until the person removes it there.
            return str(error)
        except Exception as error:
            logger.error(
                "%s unkept sign-in revocation failed: error_type=%s",
                service,
                type(error).__name__,
            )
            return unrevoked
        return None

    async def check_key(self, service: str, fields: dict[str, str]) -> CheckedKey:
        """A pasted key for `service`, once its vendor accepts it: whose it is,
        and the secret a connection keeps. Connect it with `connect`, at
        `KEY_CONSENT`: a key reaches whatever its vendor let it, so the
        connection's level is the highest a grant can take."""
        entry = self._entry(service)
        definition = entry.definition
        self._require_switched_on(service)
        if definition.adapter != "api_key" or keyless(definition):
            raise ServiceError(
                404,
                NOT_FOUND,
                f"{definition.name} is not connected with a key.",
                retryable=False,
            )
        if not _issued_to_agents(entry, self._keys_allowed(entry.definition.slug)):
            raise ServiceError(
                403, FORBIDDEN, _never_expires(definition.name), retryable=False
            )
        adapter = self._adapters.get(service)
        if not isinstance(adapter, ApiKeyAdapter):
            raise ServiceError(
                503,
                INTERNAL,
                self._reason(service, _Choice(adapter, None, "server")),
                retryable=False,
            )
        try:
            values = adapter.checked_fields(fields)
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                identity = await adapter.identify(values)
        except ServiceUnavailableError as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except TimeoutError:
            raise ServiceError(
                503,
                INTERNAL,
                f"{definition.name} did not answer in time. Please try again.",
                retryable=True,
            ) from None
        except ServiceAdapterError as error:
            raise ServiceError(
                422, VALIDATION_ERROR, str(error), retryable=False
            ) from None
        return CheckedKey(
            account_id=identity.account_id,
            label=identity.label,
            secret=adapter.secret(values),
            choices=adapter.choices(values),
        )

    async def check_paste(
        self,
        session: AsyncSession,
        service: str,
        method: PasteMethodName,
        fields: dict[str, str],
        choices: dict[str, str],
    ) -> CheckedKey:
        """A credential pasted for `service` in place of its sign-in, once the
        vendor's MCP server takes it: whose it is, and the secret a connection
        keeps. Connect it with `connect`, with `method`, at `KEY_CONSENT`: it
        reaches whatever the person let it at the vendor.

        Named by the entry's identity call where that answers with the
        credential, and otherwise by the credential itself (`identify_pasted`).
        `session` is bound to the workspace; it is committed before the vendor
        is called.
        """
        entry = self._entry(service)
        definition = entry.definition
        self._require_switched_on(service)
        paste = definition.auth.paste_method(method)
        if definition.adapter == "api_key" or paste is None:
            words, _ = credential_words(method)
            raise ServiceError(
                404,
                NOT_FOUND,
                f"{definition.name} is not connected with pasted {words}.",
                retryable=False,
            )
        refusal = self._method_refusal(definition, method)
        if refusal is not None:
            raise ServiceError(403, FORBIDDEN, refusal, retryable=False)
        # Nothing it connects could be handed out where the service can't be,
        # and the adapter that would hand it out checks it.
        choice = await self._choose(session, service)
        await session.commit()
        adapter = choice.adapter
        oauth = definition.auth.oauth
        if self._unavailable(service, choice) is not None or not isinstance(
            adapter, PastingAdapter
        ):
            reason = self._reason(service, choice)
            logger.warning(
                "%s paste refused: method=%s reason=%s", service, method, reason
            )
            raise ServiceError(503, INTERNAL, reason, retryable=False)
        try:
            if oauth is not None:
                picked = oauth.checked_choices(
                    choices,
                    definition.checked_pins(
                        adapter.pinned_choices
                        if isinstance(adapter, OAuthAdapter)
                        else {}
                    ),
                )
            elif choices:
                raise ChoicesError(f"{definition.name} takes no choices.")
            else:
                picked = {}
            values = adapter.checked_paste(paste, fields)
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                ends = await adapter.check_pasted(paste, values, picked)
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                identity = await adapter.identify_pasted(paste, values, picked)
        except ServiceUnavailableError as error:
            logger.warning(
                "%s paste refused: method=%s reason=%s", service, method, error
            )
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        except TimeoutError:
            raise ServiceError(
                503,
                INTERNAL,
                f"{definition.name} did not answer in time. Please try again.",
                retryable=True,
            ) from None
        except (ChoicesError, ServiceAdapterError) as error:
            logger.warning(
                "%s paste refused: method=%s reason=%s", service, method, error
            )
            raise ServiceError(
                422, VALIDATION_ERROR, str(error), retryable=False
            ) from None
        if ends == "never" and not self._keys_allowed(service):
            logger.warning(
                "%s paste refused: method=%s reason=never_expires", service, method
            )
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                _pasted_token_never_expires(definition.name),
                retryable=False,
            )
        return CheckedKey(
            account_id=identity.account_id,
            label=identity.label,
            secret=adapter.pasted_secret(paste, values, picked),
            choices=picked,
        )

    async def connection_access_token(
        self, session: AsyncSession, user_id: str, service: str
    ) -> str | None:
        """The person's own access token for `service`, refreshed if due, or
        None when they have not connected it. Ends `session`'s transaction.

        For listing what the person can reach (GitHub's installations and
        repositories) while choosing what to grant; never handed to an agent.
        """
        if await self._store.get_connection(session, user_id, service) is None:
            return None
        await session.commit()
        return (
            await self._access_token(
                user_id,
                service,
                await self._refresher(session, service),
                reader="owner",
            )
        ).token

    async def queue_agent_revocation(
        self, session: AsyncSession, agent_id: str, service: str
    ) -> tuple[Any, ...]:
        """End what the agent was given for `service`, in the caller's
        transaction: queue every live token issued to it, and move its grant on
        so a token being issued right now is taken back rather than recorded.
        Returns the conditions to hand `revoke_pending` once the caller has
        committed.

        Takes no connection lock, so it never waits on a refresh at the
        vendor; at most on a token being recorded, which is quick.
        """
        await self._store.bump_grant(session, agent_id, service)
        conditions = (
            ServiceTokenIssuance.tenant_id == require_tenant_id(),
            ServiceTokenIssuance.agent_id == agent_id,
            ServiceTokenIssuance.service == service,
        )
        await self.queue_revocation(session, *conditions)
        return conditions

    async def queue_revocation(self, session: AsyncSession, *conditions: Any) -> None:
        """Queue the live tokens matching `conditions`, in the caller's
        transaction, for an access change the broker does not make itself."""
        await self._store.queue_revocation(
            session,
            ServiceTokenIssuance.tenant_id == require_tenant_id(),
            ServiceTokenIssuance.revoke_requested.is_(False),
            *conditions,
        )

    async def _agent_names(
        self, session: AsyncSession, agent_ids: list[str]
    ) -> dict[str, str]:
        if not agent_ids:
            return {}
        rows = await session.execute(
            select(Agent.id, func.coalesce(Agent.display_name, Agent.name)).where(
                Agent.tenant_id == require_tenant_id(), Agent.id.in_(agent_ids)
            )
        )
        return {agent_id: name for agent_id, name in rows.tuples()}

    async def _apply_placement(
        self,
        session: AsyncSession,
        grant: ServiceGrant,
        placement: Placement,
        *,
        actor_id: str | None,
        trigger: str,
    ) -> bool:
        """Write `placement` onto `grant`, still at the revision it was read
        at, in the caller's transaction under the connection's lock; queue
        what was issued under it for revocation where it reaches less now,
        and audit what changed. Whether it was written."""
        before_resources = dict(grant.resources)
        before_chosen = dict(grant.chosen_resources)
        written = await self._store.apply_placement(
            session,
            grant.id,
            grant.revision,
            placement.resources,
            placement.chosen,
        )
        if not written:
            return False
        moved = placement.resources != before_resources
        if moved and _narrows(
            (grant.access, before_resources, grant.account_id),
            (grant.access, placement.resources, grant.account_id),
        ):
            await self._store.queue_revocation(
                session, ServiceTokenIssuance.grant_id == grant.id
            )
        before_missing = {
            repo["id"]: repo.get("reason")
            for repo in missing_repositories(before_chosen)
        }
        after_missing = {
            repo["id"]: repo.get("reason")
            for repo in missing_repositories(placement.chosen)
        }
        if moved or before_missing != after_missing:
            metrics().increment(
                SERVICE_GRANT_PLACEMENTS,
                {"trigger": trigger, "outcome": placement.state},
            )
            await record_audit_event(
                session,
                tenant_id=require_tenant_id(),
                actor_user_id=actor_id,
                action=AuditAction.SERVICE_GRANT_PLACED,
                target_type="agent",
                target_id=grant.agent_id,
                details={
                    "service": grant.service,
                    "trigger": trigger,
                    "state": placement.state,
                    "from_installation": before_resources.get("installation_id"),
                    "to_installation": placement.resources.get("installation_id"),
                    "restored": sorted(set(before_missing) - set(after_missing)),
                    "missing": [
                        {"id": repo_id, "reason": reason}
                        for repo_id, reason in sorted(after_missing.items())
                    ],
                },
            )
        return True

    async def place_grant(
        self,
        session: AsyncSession,
        grant_id: str,
        *,
        actor_id: str | None,
        trigger: str,
    ) -> ServiceGrant:
        """Place a GitHub grant again on what its owner reaches through the
        App in use now, and return it. Ends `session`'s transaction before
        asking GitHub, and commits the placement in it. A grant that names
        no repositories, or isn't GitHub's, is returned as it is."""
        grant = await self._store.get_grant_by_id(session, grant_id)
        if grant is None:
            raise ServiceError(404, NOT_FOUND, "Grant not found.", retryable=False)
        adapter = await self._adapter(session, grant.service)
        wanted = (
            adapter.wanted(dict(grant.resources), dict(grant.chosen_resources))
            if isinstance(adapter, GitHubAdapter)
            else set()
        )
        connection = await self._store.get_connection(
            session, grant.owner_id, grant.service
        )
        if (
            not isinstance(adapter, GitHubAdapter)
            or not wanted
            or connection is None
            or _pasted(connection)
            or connection.account_id != grant.account_id
        ):
            await session.commit()
            return grant
        owner_id, service, revision = grant.owner_id, grant.service, grant.revision
        client_id = connection.oauth_client_id
        await session.commit()
        access = await self._access_token(owner_id, service, adapter, reader="owner")
        try:
            async with asyncio.timeout(VENDOR_CALL_SECONDS):
                located = await adapter.locate(access.token, wanted)
        except ReauthorizationRequiredError as error:
            raise await self._needs_reauthorization(
                owner_id, service, error, reader="owner"
            ) from None
        except (ServiceUnavailableError, TimeoutError) as error:
            raise ServiceError(
                503, INTERNAL, str(error) or "GitHub didn't answer.", retryable=True
            ) from None
        except ServiceAdapterError as error:
            raise ServiceError(403, FORBIDDEN, str(error), retryable=False) from None
        try:
            await self._store.lock_connection(session, owner_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        current = await self._store.get_grant_by_id(session, grant_id)
        connection = await self._store.get_connection(session, owner_id, service)
        if (
            current is None
            or current.revision != revision
            or connection is None
            or connection.oauth_client_id != client_id
        ):
            # Changed while GitHub was asked: whoever changed it placed it.
            await session.commit()
            if current is None:
                raise ServiceError(404, NOT_FOUND, "Grant not found.", retryable=False)
            return current
        placement = adapter.placement(
            dict(current.resources),
            dict(current.chosen_resources),
            "write" if current.access == "write" else "read",
            located,
        )
        await self._apply_placement(
            session, current, placement, actor_id=actor_id, trigger=trigger
        )
        await session.commit()
        await self.revoke_withdrawn(
            session, (ServiceTokenIssuance.grant_id == grant_id,)
        )
        placed = await self._store.get_grant_by_id(session, grant_id)
        await session.commit()
        if placed is None:
            raise ServiceError(404, NOT_FOUND, "Grant not found.", retryable=False)
        return placed

    async def sweep_short_grants(
        self, session: AsyncSession, *, older_than: timedelta, limit: int
    ) -> int:
        """Place again, with their owners' sign-ins, up to `limit` grants of
        the workspace with repositories missing that were last checked
        longer than `older_than` ago, so one added back on GitHub while no
        agent asked comes back on every page. Each failure is logged and
        the rest go on. How many were checked."""
        due = list(
            await session.scalars(
                select(ServiceGrant.id)
                .where(
                    ServiceGrant.tenant_id == require_tenant_id(),
                    ServiceGrant.chosen_resources["repositories"].contains(
                        [{"state": "missing"}]
                    ),
                    or_(
                        ServiceGrant.reach_checked_at.is_(None),
                        ServiceGrant.reach_checked_at < datetime.now(UTC) - older_than,
                    ),
                )
                .order_by(ServiceGrant.reach_checked_at.asc().nulls_first())
                .limit(limit)
            )
        )
        await session.commit()
        for grant_id in due:
            try:
                await self.place_grant(
                    session, grant_id, actor_id=None, trigger="sweep"
                )
            except ServiceError as error:
                await session.rollback()
                logger.warning(
                    "Grant %s could not be checked: code=%s", grant_id, error.code
                )
        return len(due)

    async def drop_repositories(
        self,
        session: AsyncSession,
        grant: ServiceGrant,
        repository_ids: set[int],
        actor_id: str,
    ) -> ServiceGrant:
        """Take repositories the grant no longer reaches off what it chose,
        so they stop showing as missing. One it still reaches is refused:
        granting again with fewer repositories narrows a grant. Commits
        `session`."""
        grant_id, service = grant.id, grant.service
        try:
            await self._store.lock_connection(session, grant.owner_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        current = await self._store.get_grant_by_id(session, grant_id)
        if current is None:
            raise ServiceError(404, NOT_FOUND, "Grant not found.", retryable=False)
        missing = {
            repo["id"] for repo in missing_repositories(current.chosen_resources)
        }
        if not repository_ids or not repository_ids <= missing:
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                "Only repositories the grant no longer reaches can be dropped. "
                "To take one it reaches away, grant it again without it.",
                retryable=False,
            )
        repositories = [
            repo
            for repo in current.chosen_resources.get("repositories", [])
            if repo.get("id") not in repository_ids
        ]
        if not repositories:
            raise ServiceError(
                422,
                VALIDATION_ERROR,
                "That would leave the grant with no repositories. Remove the "
                "grant instead.",
                retryable=False,
            )
        written = await self._store.apply_placement(
            session,
            current.id,
            current.revision,
            dict(current.resources),
            {**current.chosen_resources, "repositories": repositories},
        )
        if not written:
            raise ServiceError(
                503,
                INTERNAL,
                "The grant changed while it was saved. Please retry.",
                retryable=True,
            )
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=actor_id,
            action=AuditAction.SERVICE_GRANT_REPOSITORIES_DROPPED,
            target_type="agent",
            target_id=current.agent_id,
            details={"service": service, "repository_ids": sorted(repository_ids)},
        )
        await session.commit()
        dropped = await self._store.get_grant_by_id(session, grant_id)
        await session.commit()
        if dropped is None:
            raise ServiceError(404, NOT_FOUND, "Grant not found.", retryable=False)
        return dropped

    async def revoke_grant(
        self, session: AsyncSession, grant: ServiceGrant, actor_id: str
    ) -> str | None:
        """Remove a grant and revoke the tokens issued under it.

        Commits `session`. Returns a warning when some of those tokens could
        not be revoked yet; the periodic tick keeps trying.
        """
        grant_id = grant.id
        agent_id = grant.agent_id
        service = grant.service
        try:
            await self._store.lock_connection(session, grant.owner_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        await self._store.queue_revocation(
            session, ServiceTokenIssuance.grant_id == grant_id
        )
        await self._store.delete_grant(session, grant_id)
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=actor_id,
            action=AuditAction.SERVICE_GRANT_REMOVED,
            target_type="agent",
            target_id=agent_id,
            details={"service": service},
        )
        await session.commit()
        return await self.revoke_withdrawn(
            session, (ServiceTokenIssuance.grant_id == grant_id,)
        )

    async def disconnect(
        self, session: AsyncSession, user_id: str, service: str
    ) -> str | None:
        """Delete a connection, its grants, and what was issued on it.

        Commits `session`, then revokes the sign-in at the vendor where the
        service allows it. Returns a warning naming whatever could not be
        revoked.
        """
        return await self._end_connection(
            session, user_id, service, actor_id=user_id, revoked_by_admin=False
        )

    async def revoke_connection(
        self, session: AsyncSession, actor_id: str, user_id: str, service: str
    ) -> str | None:
        """A workspace admin ends `user_id`'s connection, as its owner's
        disconnect does: its grants go, and what was issued is revoked. The
        caller has checked that `actor_id` administers the workspace."""
        return await self._end_connection(
            session, user_id, service, actor_id=actor_id, revoked_by_admin=True
        )

    async def _end_connection(
        self,
        session: AsyncSession,
        user_id: str,
        service: str,
        *,
        actor_id: str,
        revoked_by_admin: bool,
    ) -> str | None:
        name = self._entry(service).definition.name
        removed = await self._remove_connection(session, user_id, service)
        if removed is None:
            raise ServiceError(
                404,
                CONNECTOR_NOT_CONNECTED,
                f"{name} is not connected.",
                retryable=False,
            )
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=actor_id,
            action=AuditAction.SERVICE_CONNECTION_REVOKED
            if revoked_by_admin
            else AuditAction.SERVICE_DISCONNECTED,
            target_type="user",
            target_id=user_id,
            details={"service": service},
        )
        await session.commit()
        return await self.finish_disconnect(session, user_id, [(service, removed)])

    async def remove_connections(
        self, session: AsyncSession, user_id: str
    ) -> list[tuple[str, SignIn]]:
        """Delete every connection `user_id` holds here, in the caller's
        transaction, and queue what was issued on them.

        For removing a member: the caller commits with the membership, then
        hands the result to `finish_disconnect`.
        """
        removed = []
        for service in await self.connections(session, user_id):
            signed_in = await self._remove_connection(session, user_id, service)
            if signed_in is not None:
                removed.append((service, signed_in))
        return removed

    async def remove_everyone(
        self, session: AsyncSession, service: str, *, keep: str | None
    ) -> dict[str, SignIn]:
        """Delete every connection to `service` in the bound workspace but
        `keep`'s, with the grants on them, in the caller's transaction, and
        queue what was issued on them. For a custom connector removed, or
        made personal: the caller commits, then hands each to
        `finish_disconnect`."""
        removed: dict[str, SignIn] = {}
        for user_id in list(
            await session.scalars(
                select(ServiceConnection.user_id).where(
                    ServiceConnection.tenant_id == require_tenant_id(),
                    ServiceConnection.service == service,
                    ServiceConnection.user_id != keep if keep is not None else true(),
                )
            )
        ):
            signed_in = await self._remove_connection(session, user_id, service)
            if signed_in is not None:
                removed[user_id] = signed_in
        return removed

    async def connections(self, session: AsyncSession, user_id: str) -> list[str]:
        """The services `user_id` is connected to here: what
        `remove_connections` removes."""
        return [
            connection.service
            for connection in await self._store.list_connections(session, user_id)
        ]

    async def _remove_connection(
        self, session: AsyncSession, user_id: str, service: str
    ) -> SignIn | None:
        try:
            await self._store.lock_connection(session, user_id, service)
        except ServiceConnectionBusy as error:
            raise ServiceError(503, INTERNAL, str(error), retryable=True) from None
        connection = await self._store.get_connection(session, user_id, service)
        if connection is None:
            return None
        signed_in = self._signed_in(connection)
        await self._store.queue_revocation(
            session,
            ServiceTokenIssuance.owner_id == user_id,
            ServiceTokenIssuance.service == service,
        )
        await self._store.delete_connection(session, user_id, service)
        return signed_in

    async def finish_disconnect(
        self,
        session: AsyncSession,
        user_id: str,
        removed: list[tuple[str, SignIn]],
    ) -> str | None:
        """After the removal has committed: revoke each sign-in at its vendor,
        and the tokens issued on it. A warning names what could not be, in
        words that follow how each connection was made."""
        warnings = []
        # Where to end a sign-in Switch cannot revoke: said last.
        to_do: list[str] = []
        # Services whose revocation here also ended the tokens agents hold.
        ended: set[str] = set()
        # The grants revoked so far, with their account: a later sign-in in
        # one of them ended with it.
        grants_ended: set[tuple[tuple[str, str], str]] = set()
        for service, signed_in in removed:
            entry = self._catalog.get(service)
            name = service if entry is None else entry.definition.name
            grant = self._grant_of(
                service, signed_in.oauth_client_id, signed_in.choices
            )
            if grant is not None and (grant, signed_in.account_id) in grants_ended:
                if self._revocation_ends_tokens(service) and _holds_token(
                    signed_in.secret
                ):
                    ended.add(service)
                continue
            kept = await self._kept_in_grant(service, signed_in)
            if kept:
                logger.warning(
                    "%s sign-in not revoked: it shares a grant with kept %s "
                    "connections",
                    service,
                    ", ".join(kept),
                )
                vendor = (
                    name
                    if entry is None
                    else (entry.definition.publisher or entry.definition.name)
                )
                # "Google Docs" reads as "Docs" beside "Your Google sign-in".
                kept_names = _and_list(
                    [
                        slug
                        if (e := self._known_entry(slug)) is None
                        else e.definition.name.removeprefix(f"{vendor} ")
                        for slug in kept
                    ]
                )
                uses, them = ("uses", "it") if len(kept) == 1 else ("use", "them")
                to_do.append(
                    f"Your {vendor} sign-in stays active, because {kept_names} "
                    f"still {uses} it. It ends when you disconnect {them} too."
                )
                continue
            try:
                adapter = await self._revoker(
                    service, signed_in.oauth_client_id, signed_in.choices
                )
            except ServiceUnavailableError as error:
                logger.warning("%s sign-in not revoked: %s", service, error)
                warnings.append(str(error))
                continue
            try:
                async with asyncio.timeout(VENDOR_CALL_SECONDS):
                    revoked = await adapter.revoke_connection(
                        signed_in.secret, signed_in.method
                    )
                if revoked and grant is not None:
                    grants_ended.add((grant, signed_in.account_id))
                if (
                    revoked
                    and self._revocation_ends_tokens(service)
                    and _holds_token(signed_in.secret)
                ):
                    ended.add(service)
            except ConnectionNotRevocable as error:
                to_do.append(str(error))
                if _handed_out_for_good(self._entry(service), signed_in.method):
                    # Its note already says the keys stay valid at the vendor.
                    ended.add(service)
            except Exception as error:
                logger.error(
                    "%s sign-in revocation failed: error_type=%s",
                    service,
                    type(error).__name__,
                )
                warnings.append(
                    f"{name} could not revoke the sign-in. Revoke it in your "
                    f"{name} settings."
                )
        if removed:
            withdrawn = await self.revoke_withdrawn(
                session,
                (
                    ServiceTokenIssuance.owner_id == user_id,
                    ServiceTokenIssuance.service.in_(
                        [service for service, _ in removed]
                    ),
                ),
                ended=frozenset(ended),
            )
            if withdrawn is not None:
                warnings.append(withdrawn)
        return " ".join([*warnings, *to_do]) or None

    # ── Revocation and retention ─────────────────────────────────────────────

    async def revoke_withdrawn(
        self,
        session: AsyncSession,
        conditions: tuple[Any, ...],
        *,
        ended: frozenset[str] = frozenset(),
    ) -> str | None:
        """After an access change has committed: revoke what it withdrew, and
        say what could not be taken back.

        A token its vendor can revoke that is still pending is retried by the
        periodic tick, and lives an hour at most. One no vendor can revoke
        alone (the owner's own, passed through) stays valid until it expires;
        the warning names the service and when. `ended` names the services
        whose sign-in was just revoked at a vendor whose revocation also ends
        those tokens: the warning leaves those services out. It then also
        leaves out a token of an earlier sign-in of the same service that a
        reconnect failed to revoke, which can still be valid; that reconnect
        already warned about it.
        """
        scoped = (
            ServiceTokenIssuance.tenant_id == require_tenant_id(),
            *conditions,
        )
        pending = await self.revoke_pending(session, scoped)
        warnings = [ACCESS_WARNING] if pending else []
        unrevocable = sorted(
            slug
            for slug, entry in self._catalog.items()
            if _passes_through(entry)
            and not keyless(entry.definition)
            and slug not in ended
        )
        try:
            async with tenant_session(
                self._session_factory, require_tenant_id()
            ) as own:
                withdrawn = await self._store.withdrawn_until(own, unrevocable, scoped)
                await own.commit()
        except Exception as error:
            logger.error(
                "Could not read which withdrawn service tokens are still valid: "
                "error_type=%s",
                type(error).__name__,
            )
            warnings.append(UNREVOCABLE_UNKNOWN)
            return " ".join(warnings)
        keys = {
            slug
            for slug, method in withdrawn
            if _handed_out_for_good(self._catalog[slug], method)
        }
        tokens: dict[str, datetime] = {}
        for (slug, method), until in withdrawn.items():
            if not _handed_out_for_good(self._catalog[slug], method):
                tokens[slug] = max(until, tokens.get(slug, until))
        if tokens:
            names = " and ".join(
                self._catalog[slug].definition.name for slug in sorted(tokens)
            )
            vendors = {
                self._catalog[slug].definition.publisher
                or self._catalog[slug].definition.name
                for slug in tokens
            }
            side = (
                f"{next(iter(vendors))}'s side"
                if len(vendors) == 1
                else "the vendors' side"
            )
            until = max(tokens.values()).astimezone(UTC)
            warnings.append(
                f"The {names} token agents had before this change may stay "
                f"valid on {side} until {until:%b} {until.day}, "
                f"{until:%H:%M} UTC. Switch no longer hands it out."
            )
        for slug in sorted(keys):
            # A key that never expires: no date would be true.
            name = self._catalog[slug].definition.name
            warnings.append(
                f"Agents no longer have access. Your {name} credentials stay "
                f"valid in {name}, but Switch will no longer use them."
            )
        return " ".join(warnings) or None

    async def revoke_pending(
        self, session: AsyncSession, conditions: tuple[Any, ...]
    ) -> bool:
        """One bounded revocation pass over the bound tenant; whether any remain.

        Run after an access change has committed, so a failure here leaves the
        change in place and the tokens queued: it is logged, and the periodic
        tick tries again. The pass runs in a session of its own: a failure
        rolls that back, never `session`, whose rows the caller may still be
        reading for its response.
        """
        if session.in_transaction():
            raise RuntimeError("Commit the access change before revoking its tokens.")
        deadline = time.monotonic() + REVOCATION_BUDGET_SECONDS
        try:
            async with tenant_session(
                self._session_factory, require_tenant_id()
            ) as own:
                # Batch after batch, until none remain, a batch revokes nothing
                # (what is left keeps failing: the tick tries again), or a
                # whole batch's vendor calls no longer fit in the time. A
                # failed token sorts last, by its attempts.
                while True:
                    revoked, pending = await self._revoke_pending(own, conditions)
                    if (
                        not pending
                        or not revoked
                        or time.monotonic() + VENDOR_CALL_SECONDS > deadline
                    ):
                        return pending
        except Exception as error:
            logger.error(
                "Service token revocation is pending after a failed pass: "
                "error_type=%s",
                type(error).__name__,
            )
            return True

    async def _revoke_pending(
        self, session: AsyncSession, conditions: tuple[Any, ...]
    ) -> tuple[int, bool]:
        """One batch: how many it revoked, and whether any remain."""
        # Most workspaces hold no token at any moment: one read, and done.
        if not await self._store.holds_tokens(session):
            await session.commit()
            return 0, False
        tenant_id = require_tenant_id()
        scoped = (
            ServiceTokenIssuance.tenant_id == tenant_id,
            *conditions,
        )
        now = datetime.now(UTC)
        await session.execute(text("SET LOCAL lock_timeout = '2s'"))
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"service-revocation:{tenant_id}"},
        )
        await self._store.clear_expired(session, now)
        await self._store.queue_orphaned(session)
        # And every live token for a service now off in the workspace, by
        # whichever switch: a change that withdrew a service but could not
        # finish queueing its tokens (an organization's, across many
        # workspaces) is finished here.
        switched_off = await self.workspace_disabled(session)
        if switched_off:
            await self._store.queue_revocation(
                session,
                ServiceTokenIssuance.tenant_id == tenant_id,
                ServiceTokenIssuance.revoke_requested.is_(False),
                ServiceTokenIssuance.service.in_(switched_off),
            )
        until = now + REVOCATION_CLAIM
        rows = await self._store.claim_revocations(
            session, scoped, now=now, until=until, limit=REVOCATION_BATCH
        )
        claimed = [(row.id, row.service, row.encrypted_token) for row in rows]
        # Once per service, before the revocations run side by side. An
        # issued token is revoked with itself, so any app's adapter will do:
        # the one that applies here, or the server's where that one can't be
        # used (an organization's app whose secrets no key opens).
        adapters = {
            service: await self._here(session, service) or self._adapters.get(service)
            for service in {service for _, service, _ in claimed}
        }
        await session.commit()

        async def revoke(
            row_id: str, service: str, encrypted: str | None
        ) -> str | None:
            adapter = adapters[service]
            try:
                if adapter is None or encrypted is None:
                    raise ServiceUnavailableError(f"{service} is not available here.")
                async with asyncio.timeout(VENDOR_CALL_SECONDS):
                    await adapter.revoke_issued(self._keyring.decrypt(encrypted))
                return row_id
            except Exception as error:
                logger.error(
                    "Service token revocation failed: tenant=%s service=%s "
                    "issuance=%s error_type=%s",
                    tenant_id,
                    service,
                    row_id,
                    type(error).__name__,
                )
                return None

        revoked = [
            row_id
            for row_id in await asyncio.gather(*(revoke(*row) for row in claimed))
            if row_id
        ]
        await self._store.finish_revocations(
            session,
            claimed_ids=[row_id for row_id, _, _ in claimed],
            revoked_ids=revoked,
            until=until,
        )
        pending = await self._store.revocation_pending(session, scoped)
        await session.commit()
        return len(revoked), pending

    async def prune(self, session: AsyncSession) -> int:
        """Delete the bound tenant's issuance records past retention; commits."""
        pruned = await self._store.prune(
            session, datetime.now(UTC) - self._token_retention
        )
        await session.commit()
        return pruned
