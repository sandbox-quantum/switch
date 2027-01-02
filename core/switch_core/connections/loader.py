"""The built-in connection catalog shipped in ``connections/catalog/``.

Each ``catalog/<slug>/connection.yaml`` describes one service a user can
connect. Enabled entries ship a skill under ``catalog/<slug>/skill/``, which
each session of an agent granted the service is given; placeholder entries
ship none. The catalog is validated once, at import, so a malformed
entry stops the server rather than surfacing on the first launch.

An enabled entry also names the adapter that reaches the vendor (``adapter``:
``github``, the generic ``oauth``, or ``api_key`` for a vendor whose people
paste a key rather than sign in), says what each access level reaches
(``access``: OAuth scopes, or GitHub App permissions), which of the service's
tools each level offers (``tools``), how its sign-in is refreshed
(``auth.refresh``) and what a token it hands out is (``token``). An ``oauth``
entry also says how its OAuth client is had and where a sign-in may return
(``auth.oauth``), how the account's stable id is read (``auth.identity``), and
how its tools reach a session: the vendor's MCP servers (``mcp``), or the
vendor's command-line tool, run by the session host (``cli``). An ``api_key``
entry names the fields a person pastes and the call that checks them
(``auth.api_key``), and how the session host puts them into each MCP request's
headers or each CLI run's environment, by template. An ``oauth`` entry may also
take a credential the person pastes in place of signing in (``auth.paste``): a
token, or keys, each with the MCP headers it goes in. Placeholder entries may
leave all of those out.

An ``oauth`` entry may also name other levels a server can choose in place of
its own (``access_profiles``, chosen in ``SERVICE_ACCESS_PROFILES``), each with
the skill file sessions are then given.
"""

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from switch_core.feature_flags import KNOWN_FEATURE_FLAGS

logger = logging.getLogger(__name__)

CATALOG_ROOT = Path(__file__).parent / "catalog"
MAX_SKILL_BYTES = 32 * 1024
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
HTTPS_URL_PATTERN = r"^https://[^\s/?#]+[^\s#]*$"
JSON_PATH_PATTERN = r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$"
# A minted token is made for the one issue, so the broker holds it to the hour
# every token it hands out was always held to.
MINTED_MAX_LIFETIME = 3600
SKILL_PATH_RE = re.compile(
    r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}){0,7}$"
)
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
# A skill describes tasks, tools and limits. How a credential reaches the agent
# is its host's business, and a skill that names one invites the agent to go
# looking for it.
SKILL_FORBIDDEN = ("GH_TOKEN", "gh auth", "access token", "API key")


class CatalogError(RuntimeError):
    pass


AccessLevel = Literal["read", "write"]
ToolClass = Literal["read", "write", "destructive"]
DestructiveMode = Literal["off", "allow"]
# How a person connected a service: signed in (`oauth`), or pasted a token
# (`token`) or keys (`keys`).
ConnectionMethod = Literal["oauth", "token", "keys"]
PasteMethodName = Literal["token", "keys"]
# Who ends a pasted credential: its vendor, on the date it was made to end
# (`vendor`), or nobody until it is revoked at the vendor (`never`).
PasteExpiry = Literal["vendor", "never"]


# The catalog's categories, one list so no entry can coin a near-duplicate
# ("Monitoring" beside "Observability").
Category = Literal[
    "Source control",
    "Project management",
    "Knowledge base",
    "Productivity",
    "File storage",
    "Observability",
    "Deployment",
    "Data",
    "CRM",
    "Customer support",
    "Design",
    "Payments",
    "Meetings",
    "Marketing",
    "Analytics",
    "E-commerce",
]


AdapterName = Literal["github", "oauth", "api_key"]
RedirectMode = Literal["loopback", "core"]
# Sign-in parameters a vendor may need beyond OAuth's own. The rest of an
# authorization request is Core's to set.
AuthorizationParam = Literal["access_type", "include_granted_scopes"]


FIELD_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
HEADER_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
# A choice ends up in a URL's host or path, so it is a plain DNS-ish word.
CHOICE_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,62}$"
TEMPLATE_FIELD_RE = re.compile(r"\{([^{}]*)\}")
# What a session host puts in a template for a token that is not made of
# fields: the whole token, as an OAuth entry's servers take it.
TOKEN_PLACEHOLDER = "token"
# What an oauth entry's tool may name in `env`: the access token, and the
# customer's own origin the token answer named, for an entry that keeps one
# (`revocation_domain`). Such an entry's token reaches the session host as
# fields, the way a key's does, so the host puts each where `env` says.
OAUTH_TOKEN_FIELD = "access_token"
OAUTH_INSTANCE_FIELD = "instance_url"


def template_fields(template: str) -> list[str]:
    """The fields a template names, as `{name}`; a stray brace is refused."""
    names = TEMPLATE_FIELD_RE.findall(template)
    if TEMPLATE_FIELD_RE.sub("", template).count("{") or TEMPLATE_FIELD_RE.sub(
        "", template
    ).count("}"):
        raise ValueError(f"{template!r} has a brace that names no field")
    for name in names:
        if not re.fullmatch(FIELD_NAME_PATTERN, name):
            raise ValueError(f"{template!r} names a field that cannot be one: {name!r}")
    return names


def render(template: str, values: Mapping[str, str]) -> str:
    """`template` with each `{field}` replaced by its value."""
    return TEMPLATE_FIELD_RE.sub(lambda match: values[match.group(1)], template)


def choice_key(choices: Mapping[str, str]) -> str:
    """Choices as one stable string, which keys what is kept per choice (a
    client Core registered): empty for none, a lone choice's value, or
    several as compact JSON in the order of their names."""
    if not choices:
        return ""
    if len(choices) == 1:
        return next(iter(choices.values()))
    return json.dumps(dict(sorted(choices.items())), separators=(",", ":"))


class ChoicesError(ValueError):
    """Choices that are not an entry's own; the message is for the person."""


class ApiKeyField(BaseModel):
    """One value a person pastes, or picks, to connect.

    A `secret` field is the key itself, typed freely and never shown again.
    Any other field is either a choice among `choices` (a site, a region),
    which templates may put anywhere in a URL, or a value typed to match
    `pattern` (an account, a subdomain), which a URL may hold only as a whole
    host label of a domain the template fixes, or a whole path segment
    (`url_placements`): so it can pick an account, never another host.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    name: str = Field(pattern=FIELD_NAME_PATTERN)
    label: str = Field(min_length=1, max_length=64)
    secret: bool
    help: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[^\n]+$"
    )
    choices: list[Annotated[str, Field(pattern=CHOICE_PATTERN)]] | None = Field(
        default=None, min_length=1, max_length=20
    )
    # Matched against the whole value (`re.fullmatch`).
    pattern: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _secret_choice_or_pattern(self) -> "ApiKeyField":
        if self.name == TOKEN_PLACEHOLDER:
            raise ValueError(f"a field may not be named {TOKEN_PLACEHOLDER}")
        if [self.secret, self.choices is not None, self.pattern is not None].count(
            True
        ) != 1:
            raise ValueError(
                f"field {self.name} is a secret typed freely, a choice among "
                "choices, or a value matching a pattern: exactly one of those"
            )
        if self.choices is not None and len(set(self.choices)) != len(self.choices):
            raise ValueError(f"field {self.name} lists a choice twice")
        if self.pattern is not None:
            try:
                compiled = re.compile(self.pattern)
            except re.error as error:
                raise ValueError(
                    f"field {self.name}'s pattern is not a regular expression: {error}"
                ) from None
            if compiled.fullmatch(""):
                raise ValueError(f"field {self.name}'s pattern matches an empty value")
        return self


class AllowList(BaseModel):
    """What a vendor's admin does before it accepts Core's callback, for a
    vendor that refuses a web sign-in to an address its admin has not
    allowed. The dashboard shows it, with this server's callback, before the
    browser leaves for the vendor and again if the sign-in fails.

    `admin`: who allows it ("An Atlassian organization admin"). `steps`:
    where they do it, as one or two sentences. `docs`: the vendor's page on
    it."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    admin: str = Field(min_length=1, max_length=120, pattern=r"^[^\n]+$")
    steps: str = Field(min_length=1, max_length=400, pattern=r"^[^\n]+$")
    docs: str = Field(pattern=HTTPS_URL_PATTERN)


class OAuthClient(BaseModel):
    """How Core has its OAuth client at the vendor, and where a sign-in returns.

    `registration`: `static`, a client the operator registers and saves from
    the dashboard or names in `<client_settings>_CLIENT_CONFIG_PATH`; `dynamic`,
    one Core registers itself on first connect and stores; or `cimd`, a public
    client identified by Core's HTTPS Client ID Metadata Document URL
    (`/gateway/service-connections/<slug>/client-metadata.json`), needing no
    operator app or stored registration. `redirect`: where the browser may come
    back with the code, `core` (Core's own callback) or `loopback` (Switch
    Console's listener on 127.0.0.1). Console's sign-ins come back the first
    way listed unless the server names another; sign-ins started on the web
    always come back to `core`, so only an entry that lists it signs in on
    the web. Without
    `authorization_url` and `token_url`, both are discovered from the MCP
    server's metadata. `revocation_url` is where a disconnect revokes the
    sign-in, where the vendor has one; `revocation_discovered` revokes at the
    authorization server's advertised revocation endpoint instead. A vendor
    with neither needs `remove_access`: where the person removes Switch
    themselves, and what the sign-in does until they do, said whenever Switch
    drops one it cannot revoke.

    `revocation_ends_grant`: revoking any of an account's sign-ins through
    the client ends all of them, as Google's does. A reconnect to the same
    account through the same client then does not revoke the sign-in it
    replaces, as that would end the new one too.

    `revocation_ends_tokens`: revoking a sign-in also ends every access token
    of it that is still valid, so a disconnect that revokes it also ends the
    tokens passed through to agents, and does not say they may keep working.
    Only for an entry that passes its token through.

    `revocation_domain`: for a vendor that revokes a sign-in only at each
    customer's own host (Salesforce's My Domain). The token response's
    `instance_url`, which must be an https host under this domain, is kept with
    the sign-in and replaces the origin of `revocation_url` when it is revoked.
    The domain check means a token response cannot send the refresh token to
    any other host.

    `introspection_url`: where checking a static client asks about it, for a
    vendor whose token endpoint answers a made-up code the same whatever the
    client. The check asks the vendor to introspect a made-up token with the
    client's id and secret: an answer that the token is not active, or that
    its type is not supported, means the vendor took the client; `invalid_client`
    means it did not.

    `token_expiry`: where an access token's expiry is read. `response`, the
    token answer's `expires_in`. `introspection`, for a vendor whose token
    answer names none (Salesforce's opaque tokens): Core asks
    `introspection_url` about each new token, with the client's id and
    secret, and takes its `exp`. A token answer that does name an expiry is
    then refused, as it is not the kind of token the entry was written for.

    `omit_resource`: authorization and token requests name no `resource`
    (RFC 8707), for a vendor that narrows a token to the named resource's
    own scopes and so drops a scope the identity call needs (Pendo drops
    `read:me`). The token is then bound to no one resource. Only for
    endpoints discovered from an MCP server; named ones send none anyway.

    `unchecked`: what a static client's operator must see to themselves,
    because asking the vendor about the client cannot show it; said with every
    check that passes.

    `loopback_ports`: the only ports Switch Console's listener may use, for a
    vendor that matches a loopback redirect exactly, port included; without
    them any port is used. `prompt` is sent with every authorization, for a
    vendor that needs it (`consent`, to consent to a narrower set of scopes;
    `select_account`, to let the person choose the account), one value or
    several separated by spaces, as OAuth writes it.
    So are `authorization_params`, which only a vendor-specific key may name
    (`access_type: offline`, for a vendor that hands out a refresh token only
    when asked), never one Core sets itself.

    `choices`: what the person picks from a fixed list before signing in (a
    vendor's site or region), each a field that is never secret. The entry's
    URLs (its MCP servers', which endpoints are discovered from, its
    identity's, and its authorization, token and revocation URLs) may name
    them as `{name}`, and are rendered with the choices each sign-in and each
    connection was made with. A client Core registers is registered once per
    choice, since each may be another authorization server.

    A choice may instead be typed to a `pattern` (an account): it is then
    pinned by whoever saves the entry's static client, the operator or an
    organization admin, since that client was made in the one account, and
    is kept in the app's settings (`settings["choices"]`). Its people never
    type or pick it. A URL may hold it only as a whole host label of a domain
    the template fixes, or a whole path segment (`url_placements`), and
    every value is checked against both again each time it is used.

    `short_grant`: what a person must do on the vendor's consent page when it
    granted less than Switch asks for (a box the vendor does not always
    tick), said after "Connect again and" in place of "allow what it asks
    for.".

    `allow_list`: what the vendor's admin does before a sign-in started on
    the web can come back to Core's callback (`AllowList`); only for an entry
    that lists `core`.

    `manual_sign_in`: the dashboard may also start a sign-in that comes back
    to the loopback address, which the vendor takes without its admin, and
    the person pastes that address back; only for an entry that lists
    `loopback`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    registration: Literal["dynamic", "static", "cimd"]
    client_settings: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,62}$")
    redirect: list[RedirectMode] = Field(min_length=1)
    loopback_ports: list[Annotated[int, Field(ge=1024, le=65535)]] | None = Field(
        default=None, min_length=1, max_length=10
    )
    prompt: str | None = Field(
        default=None,
        pattern=r"^(consent|login|select_account)( (consent|login|select_account)){0,2}$",
    )
    authorization_params: dict[
        AuthorizationParam, Annotated[str, Field(pattern=r"^[A-Za-z0-9._~-]{1,64}$")]
    ] = Field(default_factory=dict)
    authorization_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    token_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    revocation_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    introspection_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    token_expiry: Literal["response", "introspection"] = "response"
    revocation_domain: str | None = Field(
        default=None, pattern=r"^[a-z0-9-]+(\.[a-z0-9-]+)+$"
    )
    revocation_discovered: bool = False
    remove_access: str | None = Field(default=None, min_length=1, max_length=400)
    revocation_ends_grant: bool = False
    revocation_ends_tokens: bool = False
    omit_resource: bool = False
    unchecked: str | None = Field(default=None, min_length=1, max_length=400)
    short_grant: str | None = Field(
        default=None, min_length=1, max_length=400, pattern=r"^[^\n]+$"
    )
    choices: list[ApiKeyField] = Field(default_factory=list, max_length=4)
    allow_list: AllowList | None = None
    manual_sign_in: bool = False
    # Some dynamic-registration servers (e.g. Calendly/Doorkeeper) reject
    # parentheses or dots in `client_name` and allow only letters, digits,
    # spaces, and hyphens.
    plain_client_name: bool = False
    # Another entry whose app this one signs in through: one client the
    # operator registers once, for several products of one vendor.
    shares_app: str | None = Field(default=None, pattern=SLUG_PATTERN)
    # What people call the app they set up, where others share it and it is
    # not this entry's own name: Google Workspace's app is "Google", the one
    # app Drive, Docs and the rest sign in through.
    app_name: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _consistent(self) -> "OAuthClient":
        if self.shares_app is not None and self.registration != "static":
            raise ValueError("shares_app is for a static client")
        if self.shares_app is not None and self.app_name is not None:
            raise ValueError("app_name names the app on the entry that owns it")
        if self.allow_list is not None and "core" not in self.redirect:
            raise ValueError("allow_list is for an entry that lists core")
        if self.manual_sign_in and "loopback" not in self.redirect:
            raise ValueError("manual_sign_in is for an entry that lists loopback")
        if self.plain_client_name and self.registration != "dynamic":
            raise ValueError("plain_client_name is for a dynamically registered client")
        names = [field.name for field in self.choices]
        if len(set(names)) != len(names):
            raise ValueError("two choices share a name")
        if any(field.secret for field in self.choices):
            raise ValueError(
                "a choice before a sign-in is picked from a list or pinned by "
                "the app, never a secret"
            )
        if self.pinned_names() and self.registration != "static":
            raise ValueError(
                "a choice typed to a pattern is pinned by the static client "
                "made in that account, so only a static client takes one"
            )
        if self.prompt is not None:
            prompts = self.prompt.split(" ")
            if len(set(prompts)) != len(prompts):
                raise ValueError("a prompt value is listed twice")
        if (self.registration == "static") != (self.client_settings is not None):
            raise ValueError(
                "client_settings names a static client's settings, and only one's"
            )
        if len(set(self.redirect)) != len(self.redirect):
            raise ValueError("a redirect mode is listed twice")
        if (self.authorization_url is None) != (self.token_url is None):
            raise ValueError(
                "authorization_url and token_url are given together, or discovered"
            )
        # The registration endpoint or CIMD support is discovered with the other endpoints.
        if (
            self.registration in ("dynamic", "cimd")
            and self.authorization_url is not None
        ):
            raise ValueError(
                "a dynamically registered or CIMD client discovers its endpoints from "
                "the MCP server"
            )
        if self.loopback_ports is not None:
            if "loopback" not in self.redirect:
                raise ValueError("loopback_ports are for a loopback redirect")
            if len(set(self.loopback_ports)) != len(self.loopback_ports):
                raise ValueError("a loopback port is listed twice")
        if self.revocation_discovered and (
            self.revocation_url is not None or self.authorization_url is not None
        ):
            raise ValueError(
                "revocation_discovered takes the revocation endpoint from the "
                "discovered metadata, so neither it nor the others are named"
            )
        if (self.revocation_ends_grant or self.revocation_ends_tokens) and (
            self.revocation_url is None and not self.revocation_discovered
        ):
            raise ValueError(
                "revocation_ends_grant and revocation_ends_tokens are for a "
                "vendor Switch revokes sign-ins at"
            )
        if self.revocation_domain is not None and self.revocation_url is None:
            raise ValueError("revocation_domain needs a revocation_url to adjust")
        if self.omit_resource and self.authorization_url is not None:
            raise ValueError(
                "omit_resource is for endpoints discovered from an MCP server; "
                "named ones are sent no resource"
            )
        if self.unchecked is not None and self.registration != "static":
            raise ValueError("unchecked is for a static client, which is checked")
        if self.introspection_url is not None:
            if self.registration != "static":
                raise ValueError(
                    "introspection_url checks a static client, which this is not"
                )
            if self.choices:
                raise ValueError(
                    "introspection_url is one URL: an entry with choices is "
                    "checked at its token endpoint"
                )
        if self.token_expiry == "introspection" and self.introspection_url is None:
            raise ValueError(
                "token_expiry: introspection asks introspection_url, which is not named"
            )
        if (
            self.revocation_url is None
            and not self.revocation_discovered
            and self.remove_access is None
        ):
            raise ValueError(
                "a vendor Switch cannot revoke a sign-in at needs remove_access: "
                "where people remove Switch themselves"
            )
        return self

    def pinned_names(self) -> set[str]:
        """The choices the entry's app pins, rather than people pick."""
        return {field.name for field in self.choices if field.pattern is not None}

    def checked_choices(
        self, submitted: Mapping[str, str], pinned: Mapping[str, str]
    ) -> dict[str, str]:
        """`submitted` as this entry's choices: each listed one picked from
        its list, each pinned one the app's own (`pinned`, already held to
        its pattern by `ConnectionDefinition.checked_pins`), which may be
        left out, and nothing else. `ChoicesError` says what does not fit."""
        expected = {field.name: field for field in self.choices}
        unknown = sorted(set(submitted) - set(expected))
        if unknown:
            raise ChoicesError(f"There is no choice named {', '.join(unknown)}.")
        values: dict[str, str] = {}
        for name, field in expected.items():
            value = submitted.get(name)
            if field.pattern is not None:
                own = pinned.get(name)
                if own is None:
                    raise ChoicesError(
                        f"The app that signs people in sets no {field.label}."
                    )
                if value is not None and value != own:
                    raise ChoicesError(
                        f"{field.label} is set by the app that signs people in, "
                        f"to {own}."
                    )
                values[name] = own
                continue
            listed = field.choices or []
            if value is None:
                raise ChoicesError(f"{field.label} is required.")
            if value not in listed:
                raise ChoicesError(f"{field.label} must be one of {', '.join(listed)}.")
            values[name] = value
        return values

    def first_choices(self, pinned: Mapping[str, str]) -> dict[str, str]:
        """The first of each listed choice's list, and the pinned ones."""
        return self.checked_choices(
            {
                field.name: (field.choices or [])[0]
                for field in self.choices
                if field.pattern is None
            },
            pinned,
        )


class ConnectionIdentity(BaseModel):
    """Read account identity from an authenticated GET, an MCP tool result,
    the vendor's RFC 7662 introspection answer for the token, or the token
    response the sign-in's code was exchanged for (`token_response`), for a
    vendor that names its user there and has no call that does.

    `arguments` go to the MCP tool in place of `{}`. They are fixed catalog
    text, such as a self-reference that the vendor documents as the caller
    ("me"). A value never comes from a person or from the vendor, so it has
    no template braces and no control characters.

    A `0` in a path indexes a list, for a vendor that answers with the one
    account a sign-in reaches inside a list (Supabase's organizations). The
    list must hold exactly that one entry, or the sign-in fails."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    mcp_tool: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,128}$")
    arguments: (
        dict[
            Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")],
            Annotated[str, Field(pattern=r"^[^{}\x00-\x1f\x7f-\x9f]{1,64}$")],
        ]
        | None
    ) = Field(default=None, min_length=1, max_length=4)
    introspection: bool = False
    token_response: bool = False
    # For an MCP server that offers no caller-identity endpoint (no REST /me
    # accepted by its token, no /userinfo or /introspect, no identity fields in
    # the token response, and no whoami MCP tool): Switch verifies the token
    # with an MCP initialize handshake and assigns a fresh per-sign-in synthetic
    # account_id so reconnecting always fails safe and resets existing grants.
    opaque: bool = False
    account_id: (
        Annotated[str, Field(pattern=JSON_PATH_PATTERN)]
        | Annotated[
            list[Annotated[str, Field(pattern=JSON_PATH_PATTERN)]],
            Field(min_length=2, max_length=8),
        ]
        | None
    ) = None
    label: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def _one_source(self) -> "ConnectionIdentity":
        sources = (
            self.url is not None,
            self.mcp_tool is not None,
            self.introspection,
            self.token_response,
            self.opaque,
        )
        if sum(sources) != 1:
            raise ValueError(
                "identity needs exactly one of url, mcp_tool, introspection, "
                "token_response or opaque"
            )
        if self.arguments is not None and self.mcp_tool is None:
            raise ValueError("arguments are for an mcp_tool identity")
        if self.opaque:
            if self.account_id is not None:
                raise ValueError("opaque identity assigns its own account_id")
            if self.label and not re.fullmatch(r"[A-Za-z0-9 ._()-]{1,64}", self.label):
                raise ValueError(
                    "opaque identity label must be plain text (letters, digits, spaces, . _ ( ) -)"
                )
            return self
        if self.account_id is None:
            raise ValueError("identity needs account_id unless opaque is true")
        if not self.label or not re.fullmatch(JSON_PATH_PATTERN, self.label):
            raise ValueError(f"identity label must be a JSON path: {self.label!r}")
        if isinstance(self.account_id, list) and len(set(self.account_id)) != len(
            self.account_id
        ):
            raise ValueError("account_id lists a path twice")
        paths = (
            self.account_id if isinstance(self.account_id, list) else [self.account_id]
        )
        for path in [*paths, self.label]:
            if any(part.isdigit() and part != "0" for part in path.split(".")):
                raise ValueError(
                    f"identity path {path} indexes a list, which must hold "
                    "exactly one entry, so it indexes it with 0"
                )
        return self


class ApiKeyIdentity(BaseModel):
    """The call that checks a pasted key and says whose it is: `method` to
    `url`, with `headers`, each a template of the fields, and for a POST a
    JSON `body` or a `form`, whose values are templates of the fields too (a
    client credential exchanged for a token, which the check then drops).
    The key goes in the headers or the form, never the URL. `account_id` and
    `label` are dotted paths in its JSON answer; without `account_id` the
    account is the key itself (its SHA-256), and without `label` the
    connection is named by the service and its choices."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    method: Literal["GET", "POST"]
    url: str = Field(pattern=HTTPS_URL_PATTERN)
    headers: dict[Annotated[str, Field(pattern=HEADER_NAME_PATTERN)], str] = Field(
        default_factory=dict
    )
    body: dict[str, object] | None = None
    form: (
        dict[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")], str]
        | None
    ) = Field(default=None, min_length=1, max_length=8)
    account_id: str | None = Field(default=None, pattern=JSON_PATH_PATTERN)
    label: str | None = Field(default=None, pattern=JSON_PATH_PATTERN)

    @model_validator(mode="after")
    def _body_for_post(self) -> "ApiKeyIdentity":
        if self.body is not None and self.form is not None:
            raise ValueError("an identity call sends a JSON body or a form, not both")
        sends = self.body is not None or self.form is not None
        if sends != (self.method == "POST"):
            raise ValueError("a POST identity call sends a body, and only one does")
        if not self.headers and self.form is None:
            raise ValueError("an identity call sends the key in headers or a form")
        return self

    def templates(self) -> list[str]:
        """The header and form values, which name the fields."""
        return [*self.headers.values(), *(self.form or {}).values()]


class ApiKeySignIn(BaseModel):
    """How a person connects with a key: the fields they paste or pick, the
    call that checks them, and where they make the key (`help_url`).
    `revoke` is the sentence a disconnect ends with, on how to end the key at
    the vendor, where the vendor's way is more than revoking a key."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    fields: list[ApiKeyField] = Field(min_length=1, max_length=4)
    identity: ApiKeyIdentity
    help_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    revoke: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[^\n]+$"
    )

    @model_validator(mode="after")
    def _fields_used_well(self) -> "ApiKeySignIn":
        names = [field.name for field in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("two fields share a name")
        if not any(field.secret for field in self.fields):
            raise ValueError("an api_key sign-in has at least one secret field")
        check_templates(
            fields=self.field_names(),
            choices=self.choice_names(),
            patterns=self.pattern_names(),
            urls=[self.identity.url],
            values=self.identity.templates(),
            where="the identity call",
        )
        return self

    def field_names(self) -> set[str]:
        return {field.name for field in self.fields}

    def choice_names(self) -> set[str]:
        return {field.name for field in self.fields if field.choices is not None}

    def pattern_names(self) -> set[str]:
        return {field.name for field in self.fields if field.pattern is not None}


def url_placements(url: str) -> dict[str, set[str]]:
    """Where a URL template puts each field it names: `host` for a whole host
    label followed only by labels the template fixes (at least a domain and
    its suffix), `path` for a whole path segment, `other` for anywhere else.
    Nothing in an authority with user info or a port is `host`: the host may
    then be another name than the labels suggest."""
    template_fields(url)
    rest = url.removeprefix("https://")
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    tail = rest[len(host) :]
    path = re.split(r"[?#]", tail, maxsplit=1)[0].removeprefix("/")
    tail = tail.removeprefix("/")
    placed: dict[str, set[str]] = {}
    plain = "@" not in host and ":" not in host
    labels = host.split(".")
    for index, label in enumerate(labels):
        after = labels[index + 1 :]
        fixed = plain and len(after) >= 2 and not any("{" in part for part in after)
        for name in TEMPLATE_FIELD_RE.findall(label):
            whole = label == "{" + name + "}"
            placed.setdefault(name, set()).add("host" if whole and fixed else "other")
    for segment in path.split("/"):
        for name in TEMPLATE_FIELD_RE.findall(segment):
            whole = segment == "{" + name + "}"
            placed.setdefault(name, set()).add("path" if whole else "other")
    for name in TEMPLATE_FIELD_RE.findall(tail[len(path) :]):
        placed.setdefault(name, set()).add("other")
    return placed


# What a pattern field may hold where a URL puts it, whatever its pattern
# allows: one DNS label in a host, never an internationalized one (`xn--`),
# which can spell a look-alike of another name; one unreserved segment in a
# path.
HOST_LABEL_RE = re.compile(
    r"^(?![Xx][Nn]--)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
PATH_SEGMENT_RE = re.compile(r"^(?!\.{1,2}$)[A-Za-z0-9._~-]{1,255}$")


def fits_placement(value: str, places: set[str]) -> bool:
    """Whether `value` stays where `places` (`url_placements`) put it."""
    return ("host" not in places or bool(HOST_LABEL_RE.fullmatch(value))) and (
        "path" not in places or bool(PATH_SEGMENT_RE.fullmatch(value))
    )


def check_templates(
    *,
    fields: set[str],
    choices: set[str],
    patterns: set[str],
    urls: list[str],
    values: list[str],
    where: str,
) -> None:
    """Templates name only the entry's `fields`; a URL names only its `choices`,
    the fields picked from a list, never a secret, and its pattern fields where
    they cannot change the host."""
    for url in urls:
        for name, places in url_placements(url).items():
            if name in patterns:
                if "other" in places:
                    raise ValueError(
                        f"{where}'s URL may hold field {name!r} only as a whole "
                        "host label of a fixed domain or a whole path segment"
                    )
            elif name not in choices:
                kinds = (
                    "a choice field, or a pattern field"
                    if patterns
                    else "a choice field"
                )
                raise ValueError(f"{where}'s URL may name only {kinds}, not {name!r}")
    for value in values:
        for name in template_fields(value):
            if name not in fields:
                raise ValueError(f"{where} names an unknown field {name!r}")


class PasteMethod(BaseModel):
    """A way to connect an OAuth entry's service by pasting a credential the
    person made at the vendor, in place of signing in (`auth.paste`).

    `name` is how the connection records it was made: `token` or `keys`.
    `fields` are what the person pastes, each secret and typed freely; what
    they pick (a site) is the entry's own `auth.oauth.choices`, shared with
    its sign-in. `headers` are the MCP request headers the credential goes in,
    templates of the fields and the choices; the entry's identity call is made
    with them too. GitHub's single method, a personal access token, has no
    MCP server: its headers are those its check at GitHub's API is made with.
    `expires`: `vendor` for a credential its vendor ends on the date it was
    made to end, which Switch neither asks for nor stores;
    `never` for one that works until someone revokes it at the vendor, which
    a server offers only where it allows such keys (`ALLOW_NON_EXPIRING_KEYS`).

    `alias`, for a one-field method, is a pattern anchored at the start of the
    pasted value whose one group, itself starting there, is the part the
    vendor shows people (a token's public portion): it names the connection
    where the vendor will not say whose the credential is. `help_url` is where
    the person reads how to make one; `create_url`, where the vendor offers
    it, opens the vendor's form for a new one already filled in for Switch;
    `manage_url` is the vendor's page listing the ones a person has made,
    where one is deleted. `tip` is one short line shown beside the form, for
    what the vendor's form gets wrong most often.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    name: PasteMethodName
    label: str = Field(min_length=1, max_length=64)
    fields: list[ApiKeyField] = Field(min_length=1, max_length=4)
    headers: dict[Annotated[str, Field(pattern=HEADER_NAME_PATTERN)], str] = Field(
        min_length=1, max_length=8
    )
    expires: PasteExpiry
    alias: str | None = Field(default=None, min_length=3, max_length=200)
    create_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    manage_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    help_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    tip: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def _consistent(self) -> "PasteMethod":
        names = [field.name for field in self.fields]
        if len(set(names)) != len(names):
            raise ValueError(f"paste method {self.name}: two fields share a name")
        if not all(field.secret for field in self.fields):
            raise ValueError(
                f"paste method {self.name}'s fields are what is pasted, each a "
                "secret; what is picked is the entry's auth.oauth.choices"
            )
        if self.alias is not None:
            if len(self.fields) != 1:
                raise ValueError(
                    f"paste method {self.name}'s alias names a one-field credential"
                )
            try:
                pattern = re.compile(self.alias)
            except re.error as error:
                raise ValueError(
                    f"paste method {self.name}'s alias is not a pattern: {error}"
                ) from None
            if not self.alias.startswith("^(") or pattern.groups != 1:
                raise ValueError(
                    f"paste method {self.name}'s alias starts ^( and has one group: "
                    "the public part, at the start of the value"
                )
        return self

    def field_names(self) -> set[str]:
        return {field.name for field in self.fields}

    def alias_of(self, values: Mapping[str, str]) -> str | None:
        """The public part of a pasted one-field credential, where `alias`
        finds one shorter than the value; None otherwise."""
        if self.alias is None:
            return None
        value = values[self.fields[0].name]
        match = re.match(self.alias, value)
        if match is None or match.start(1) != 0 or not match.group(1):
            return None
        return match.group(1) if match.end(1) < len(value) else None


class ConnectionAuth(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["oauth", "api_key"]
    # rotating: each refresh returns a new refresh token and spends the old
    # one, so two refreshes must never race. reusable: the refresh token
    # survives its use. none: the stored secret is used as it is.
    refresh: Literal["rotating", "reusable", "none"] | None = None
    oauth: OAuthClient | None = None
    identity: ConnectionIdentity | None = None
    api_key: ApiKeySignIn | None = None
    # Credentials an oauth or github entry takes pasted, in place of a sign-in.
    paste: list[PasteMethod] = Field(default_factory=list, max_length=2)

    def paste_method(self, name: str) -> PasteMethod | None:
        return next((method for method in self.paste if method.name == name), None)


class TokenPolicy(BaseModel):
    """What a token the broker hands out is.

    `minted`: made for the one issue and narrowed to the grant (GitHub's
    installation tokens). `pass_through`: the owner's own access token, shared
    by every agent they grant, which can be neither narrowed nor revoked per
    agent. `max_lifetime`, in seconds, is the longest the credential handed
    out may stay valid at the vendor; one valid for longer is refused. It is
    null for a credential that never expires (a pasted key): Switch could
    neither take such a credential back nor wait for it to lapse, so it is
    never handed to an agent. For an OAuth entry it bounds the sign-in's
    access token only: a credential pasted in place of the sign-in
    (`auth.paste`) ends when its vendor ends it, and is handed out for an
    hour at a time.

    `note` is shown to people beside how long agent access lasts, for a
    vendor that limits it further (Sentry's renewed tokens outlive the cap,
    so agents have Sentry for up to an hour after each sign-in).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["minted", "pass_through"]
    max_lifetime: Annotated[int, Field(ge=300, le=7 * 24 * 3600)] | None
    note: str | None = Field(
        default=None, min_length=1, max_length=400, pattern=r"^[^\n]+$"
    )

    @property
    def issued_to_agents(self) -> bool:
        return self.max_lifetime is not None

    @model_validator(mode="after")
    def _minted_within_the_hour(self) -> "TokenPolicy":
        if self.kind == "minted" and (
            self.max_lifetime is None or self.max_lifetime > MINTED_MAX_LIFETIME
        ):
            raise ValueError(
                f"a minted token lives at most {MINTED_MAX_LIFETIME} seconds"
            )
        return self


class McpServer(BaseModel):
    """One vendor MCP server. `headers` are an api_key entry's, templates of
    its fields; an OAuth entry's server takes the token as a bearer.

    `read_url` is the same server in the vendor's own read-only mode, which a
    read grant is given in place of `url`: for a vendor whose tools both read
    and write (a SQL tool), where listing tools by level cannot hold a grant
    to reading. It differs from `url` only in its query.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    name: str = Field(pattern=SLUG_PATTERN)
    url: str = Field(pattern=HTTPS_URL_PATTERN)
    read_url: str | None = Field(default=None, pattern=HTTPS_URL_PATTERN)
    headers: dict[Annotated[str, Field(pattern=HEADER_NAME_PATTERN)], str] | None = (
        Field(default=None, min_length=1)
    )

    @model_validator(mode="after")
    def _read_url_is_the_same_server(self) -> "McpServer":
        if self.read_url is None:
            return self
        url, read = urlsplit(self.url), urlsplit(self.read_url)
        if (read.scheme, read.netloc, read.path) != (url.scheme, url.netloc, url.path):
            raise ValueError(
                f"MCP server {self.name}'s read_url is the same server as its url, "
                "differing only in the query"
            )
        if not read.query or read.query == url.query:
            raise ValueError(
                f"MCP server {self.name}'s read_url names the read-only mode in "
                "its query"
            )
        return self

    def url_for(self, access: str) -> str:
        """Where a grant at `access` calls the server."""
        if access == "read" and self.read_url is not None:
            return self.read_url
        return self.url


class ConnectionMcp(BaseModel):
    """The vendor's MCP servers a session calls, each under its own name."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    servers: list[McpServer] = Field(min_length=1)

    @model_validator(mode="after")
    def _distinct(self) -> "ConnectionMcp":
        names = [server.name for server in self.servers]
        if len(set(names)) != len(names):
            raise ValueError("two MCP servers share a name")
        # The session's own Switch server goes by this name.
        if "switch" in names:
            raise ValueError("an MCP server may not be named switch")
        return self


ENV_NAME_PATTERN = r"^[A-Z][A-Z0-9_]{0,62}$"
COMMAND_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,62}$"
FLAG_PATTERN = r"^(-[A-Za-z]|--[a-z0-9][a-z0-9-]{0,62})$"


class TokenRefused(BaseModel):
    """How a run of the tool says the vendor refused its token: its exit code,
    and a value at a dotted path in the JSON it writes to standard output."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    exit_code: int = Field(ge=1, le=255)
    json_path: str = Field(pattern=JSON_PATH_PATTERN)
    value: int | str


class PathArgument(BaseModel):
    """A command's positional argument that is a local file: the one right
    after the word `after`, wherever that word stands."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    after: str = Field(pattern=r"^\+?[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
    direction: Literal["read", "write"]


ReleaseTarget = Literal[
    "darwin-arm64", "darwin-x64", "linux-arm64", "linux-x64", "win32-x64"
]


class ReleaseBuild(BaseModel):
    """One machine's build: the archive, its SHA-256, and where the binary is
    inside it."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    url: str = Field(pattern=HTTPS_URL_PATTERN)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: str = Field(
        pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}){0,3}$"
    )


class CliRelease(BaseModel):
    """The tool's pinned release. A session host downloads the archive for its
    own machine (`<platform>-<arch>`, as Node names them), refuses it unless
    its SHA-256 matches, and runs the binary from it. A machine without a
    build cannot run the tool."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$")
    targets: dict[ReleaseTarget, ReleaseBuild] = Field(min_length=1)


class ConnectionCli(BaseModel):
    """The vendor's command-line tool, which a session reaches as one Switch
    tool: the session host checks each command and runs `binary` itself, never
    through a shell.

    `name` is the tool's name in the session. The token goes only into
    `token_env` in the run's own environment (an api_key entry's fields into
    `env`'s variables, by template; an oauth entry may name `env` instead of
    `token_env`, see `OAUTH_ENV_FIELDS`); `config_env`, where the tool has
    one, names a configuration folder made for the session. A command's first
    argument must be in `allow` and not in `deny`, which also names flags
    refused anywhere in a command. `commands`, where given, are the only
    commands that run: a command must begin with one of them, word for word,
    and whatever follows must start with an option, so no further word can
    turn it into another command. It is for a tool whose first word does not
    tell a read from a delete (`sf data query`, `sf data delete`). A session
    host that does not say it holds commands to them is refused the tool's
    token. `path_flags` are the flags whose value is a
    local file, read or written, and `path_args` the positional arguments that
    are; the session host keeps both inside the session's folder. Output past `output_cap_bytes` goes to a file, and a run
    is stopped after `timeout_s`. A run that ends as `token_refused` says is
    run once more with a token asked for again. `release` pins the build every
    session runs.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    name: str = Field(pattern=SLUG_PATTERN)
    binary: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
    token_env: str | None = Field(default=None, pattern=ENV_NAME_PATTERN)
    # An api_key entry's: each variable set in the run, a template of its fields.
    env: dict[Annotated[str, Field(pattern=ENV_NAME_PATTERN)], str] | None = Field(
        default=None, min_length=1, max_length=8
    )
    config_env: str | None = Field(default=None, pattern=ENV_NAME_PATTERN)
    allow: list[Annotated[str, Field(pattern=COMMAND_PATTERN)]] = Field(min_length=1)
    deny: list[Annotated[str, Field(pattern=f"{COMMAND_PATTERN}|{FLAG_PATTERN}")]]
    commands: (
        list[
            Annotated[
                list[Annotated[str, Field(pattern=COMMAND_PATTERN)]],
                Field(min_length=1, max_length=6),
            ]
        ]
        | None
    ) = Field(default=None, min_length=1, max_length=40)
    path_flags: dict[
        Annotated[str, Field(pattern=FLAG_PATTERN)], Literal["read", "write"]
    ]
    path_args: list[PathArgument]
    output_cap_bytes: int = Field(ge=1024, le=10 * 1024 * 1024)
    timeout_s: int = Field(ge=5, le=600)
    token_refused: TokenRefused
    release: CliRelease

    @model_validator(mode="after")
    def _consistent(self) -> "ConnectionCli":
        if self.name == "switch":
            raise ValueError("a command-line tool may not be named switch")
        if len(set(self.allow)) != len(self.allow):
            raise ValueError("a command is allowed twice")
        both = sorted(set(self.allow) & set(self.deny))
        if both:
            raise ValueError(f"commands both allowed and denied: {both}")
        if self.commands is not None:
            if len({tuple(command) for command in self.commands}) != len(self.commands):
                raise ValueError("a command is listed twice")
            first_words = {command[0] for command in self.commands}
            if first_words != set(self.allow):
                raise ValueError(
                    "allow names the first word of each of commands, and no other"
                )
        denied_paths = sorted(set(self.path_flags) & set(self.deny))
        if denied_paths:
            raise ValueError(f"path flags that are also denied: {denied_paths}")
        afters = [argument.after for argument in self.path_args]
        if len(set(afters)) != len(afters):
            raise ValueError("a path argument is named twice")
        if (self.token_env is None) == (self.env is None):
            raise ValueError(
                "a command-line tool takes its token in token_env, or its key's "
                "fields in env: one of the two"
            )
        if self.config_env is not None and (
            self.config_env == self.token_env or self.config_env in (self.env or {})
        ):
            raise ValueError("config_env names a variable the credential sets")
        return self


class LevelAccess(BaseModel):
    """What one access level reaches: OAuth scopes, or GitHub App permissions."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    scopes: list[str] | None = None
    permissions: dict[str, AccessLevel] | None = None
    # App permissions a token asks for only where the App's installation
    # has accepted them, at no more than it accepted: one added to the App
    # later reaches each installation once its owner accepts it, and an
    # installation that has not still gets `permissions`.
    optional_permissions: dict[str, AccessLevel] | None = None
    # The scopes a token answer must name for the sign-in to reach this
    # level, where the vendor answers a scope in its own words: Snowflake
    # answers session:role:all with the role it signed in under.
    granted_scopes: list[str] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "LevelAccess":
        if (self.scopes is None) == (self.permissions is None):
            raise ValueError("an access level holds scopes or permissions, not both")
        if self.permissions == {}:
            raise ValueError("an access level needs at least one scope or permission")
        if self.optional_permissions is not None:
            if self.permissions is None:
                raise ValueError("optional_permissions needs permissions")
            if not self.optional_permissions:
                raise ValueError("optional_permissions needs at least one permission")
            if set(self.optional_permissions) & set(self.permissions):
                raise ValueError(
                    "a permission is either required or optional, not both"
                )
            if "workflows" in self.optional_permissions:
                raise ValueError("workflows cannot be granted")
        if self.granted_scopes is not None:
            if self.scopes is None:
                raise ValueError("granted_scopes needs scopes")
            if not self.granted_scopes:
                raise ValueError("granted_scopes needs at least one scope")
            if not set(self.granted_scopes) <= set(self.scopes):
                raise ValueError("granted_scopes must be among the level's scopes")
        return self

    @property
    def answered_scopes(self) -> list[str]:
        """The scopes a token answer must name to reach this level."""
        if self.granted_scopes is not None:
            return list(self.granted_scopes)
        return list(self.scopes or [])


# A scope as a token answer lists it: one printable word.
SCOPE_PATTERN = r"^[\x21-\x7e]{1,256}$"


class ConsentMarkers(BaseModel):
    """How a sign-in's level is read where the scopes asked for cannot tell
    it: a vendor whose consent page offers levels of its own, and whose
    token answers with its own list of permissions. The level is `write`
    where the token's scope holds the `write` marker, `read` where it holds
    only the `read` one; with neither, the sign-in is refused."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    read: str = Field(pattern=SCOPE_PATTERN)
    write: str = Field(pattern=SCOPE_PATTERN)

    @model_validator(mode="after")
    def _distinct(self) -> "ConsentMarkers":
        if self.read == self.write:
            raise ValueError("the read and write consent markers are one scope")
        return self


class ConnectionAccess(BaseModel):
    """What each level reaches, and, where the scopes cannot say which one a
    sign-in was given, the markers that do (`consent`).

    An entry offers a read level, a write level, or both. A write level alone
    is for an OAuth vendor whose scopes cannot make a sign-in read-only: every
    connection to it is then write, and nothing calls it read."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    read: LevelAccess | None = None
    write: LevelAccess | None = None
    unscoped: bool = False
    consent: ConsentMarkers | None = None
    # What these levels leave out that a person would expect them to reach,
    # in one line for people to read; null where they reach the whole service.
    limit: str | None = Field(
        default=None, min_length=1, max_length=120, pattern=r"^[^\n]+$"
    )

    @model_validator(mode="after")
    def _scopes_match_consent(self) -> "ConnectionAccess":
        levels = [level for level in (self.read, self.write) if level is not None]
        if not levels:
            raise ValueError("access names a read level, a write level or both")
        if self.unscoped:
            if self.write is None or any(level.scopes != [] for level in levels):
                raise ValueError("unscoped access needs empty read and write scopes")
            if self.consent is not None:
                raise ValueError("unscoped access is always write: it has no markers")
        elif any(level.scopes == [] for level in levels):
            raise ValueError("an access level needs at least one scope or permission")
        return self


class AccessProfile(BaseModel):
    """Levels a server may choose for an entry in place of its own
    (`SERVICE_ACCESS_PROFILES`), and the skill file, under `skill/`, that says
    what they reach. For a vendor that reviews an app before it may ask for
    some scopes: a server whose app has not passed can still offer the rest."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    access: ConnectionAccess
    skill: str = Field(pattern=SKILL_PATH_RE.pattern)

    @model_validator(mode="after")
    def _says_what_it_leaves_out(self) -> "AccessProfile":
        if self.access.limit is None:
            raise ValueError(
                "an access profile reaches less than its entry: its access "
                "names the limit, for people to read"
            )
        return self


class ConnectionTools(BaseModel):
    """The service's tools by level.

    `listed`: each level's tools are named, and a write grant gets both lists.
    A vendor tool on neither list is offered to no grant.
    `vendor_labels`: the vendor's own MCP tool annotations decide the levels,
    read off its tool list in each session: a read grant is offered only the
    tools annotated `readOnlyHint: true`, and a write grant every non-blocked
    tool. A tool without the annotation counts as write. `never` names tools
    no grant may have whatever their label; `destructive` optionally overrides
    specific tools as destructive.
    `classified`: combines optional catalog overrides (`read`, `write`,
    `destructive`, `never`) with vendor MCP tool annotations (`readOnlyHint`,
    `destructiveHint`). Catalog overrides win first; an unlabeled tool
    defaults to `write`.
    `pass_through`: the vendor's own tool list is offered as it is, until its
    tools are classified by level.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    mode: Literal["listed", "vendor_labels", "classified", "pass_through"]
    read: list[str] | None = None
    write: list[str] | None = None
    destructive: list[str] | None = None
    never: list[str] | None = None

    @model_validator(mode="after")
    def _disjoint(self) -> "ConnectionTools":
        if self.never is not None and self.mode not in ("vendor_labels", "classified"):
            raise ValueError(
                "only vendor_labels or classified tools name tools never offered"
            )
        if self.destructive is not None and self.mode not in (
            "vendor_labels",
            "classified",
        ):
            raise ValueError(
                "only vendor_labels or classified tools name destructive overrides"
            )
        if self.mode in ("pass_through", "vendor_labels"):
            if self.read is not None or self.write is not None:
                raise ValueError(f"{self.mode} tools are not listed by level")
            if self.destructive is not None and self.never is not None:
                both = sorted(set(self.destructive) & set(self.never))
                if both:
                    raise ValueError(
                        f"tools listed under both destructive and never: {both}"
                    )
            return self
        if self.mode == "classified":
            buckets = {
                "read": set(self.read or ()),
                "write": set(self.write or ()),
                "destructive": set(self.destructive or ()),
                "never": set(self.never or ()),
            }
            names = list(buckets)
            for idx, first in enumerate(names):
                for second in names[idx + 1 :]:
                    both = sorted(buckets[first] & buckets[second])
                    if both:
                        raise ValueError(
                            f"tools listed under both {first} and {second}: {both}"
                        )
            return self
        if self.read is None or self.write is None:
            raise ValueError("listed tools name a read and a write list")
        both = sorted(set(self.read) & set(self.write))
        if both:
            raise ValueError(f"tools listed under both read and write: {both}")
        return self


class ConnectionLinks(BaseModel):
    """The vendor's own pages a connector's profile points people to."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    documentation: str = Field(pattern=HTTPS_URL_PATTERN)
    support: str = Field(pattern=HTTPS_URL_PATTERN)
    privacy: str = Field(pattern=HTTPS_URL_PATTERN)


class ConnectionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    slug: str = Field(pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=64)
    category: Category
    description: str = Field(min_length=1, max_length=200, pattern=r"^[^\n]+$")
    enabled: bool
    feature_flag: str | None = None
    # Who makes the service, and its own pages, as its profile shows them.
    # Every shipped entry that can be connected names both.
    publisher: str | None = Field(default=None, min_length=1, max_length=64)
    links: ConnectionLinks | None = None
    adapter: AdapterName | None = None
    auth: ConnectionAuth
    token: TokenPolicy | None = None
    mcp: ConnectionMcp | None = None
    cli: ConnectionCli | None = None
    access: ConnectionAccess | None = None
    access_profiles: dict[
        Annotated[str, Field(pattern=SLUG_PATTERN)], AccessProfile
    ] = Field(default_factory=dict)
    tools: ConnectionTools | None = None
    # The feature flag (`switch_core.feature_flags`) the entry is offered
    # under: with it off, the server leaves the entry out (`offered_catalog`).
    flag: str | None = None
    # Whether a person picks the level before signing in, where the entry
    # offers more than one. Off, a sign-in asks for the highest, and grants
    # may then use up to it.
    pick_level_at_connect: bool = False
    # The entries that take this one's place: it is no longer connected anew,
    # and its connections keep working until their owners move.
    replaced_by: list[Annotated[str, Field(pattern=SLUG_PATTERN)]] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _enabled_is_complete(self) -> "ConnectionDefinition":
        if (
            self.feature_flag is not None
            and self.feature_flag not in KNOWN_FEATURE_FLAGS
        ):
            raise ValueError(
                f"feature_flag names unknown feature flag {self.feature_flag!r}"
            )
        if self.enabled:
            missing = [
                name
                for name, value in (
                    ("adapter", self.adapter),
                    ("token", self.token),
                    # A key reaches whatever its vendor let it; no level is named.
                    ("access", self.access or self.adapter == "api_key" or None),
                    ("tools", self.tools),
                    ("auth.refresh", self.auth.refresh),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"an enabled entry needs {', '.join(missing)}")
        if self.access is not None and self.access.unscoped and self.adapter != "oauth":
            raise ValueError("only an oauth entry can have unscoped access")
        if self.access is not None and self.access.limit is not None:
            raise ValueError(
                "limit is for an access profile: an entry's own levels reach "
                "the whole service"
            )
        if self.access is not None and self.access.consent is not None:
            if self.adapter != "oauth":
                raise ValueError("only an oauth entry reads its consent from markers")
            if self.access.read is None or self.access.write is None:
                raise ValueError(
                    "consent markers tell read from write: the entry names both levels"
                )
        if (
            self.access is not None
            and self.access.read is None
            and self.adapter != "oauth"
        ):
            raise ValueError("only an oauth entry offers a write level alone")
        if self.adapter == "github":
            self._check_github()
        elif self.adapter == "oauth":
            self._check_oauth()
        elif self.adapter == "api_key":
            self._check_api_key()
        if self.access_profiles:
            self._check_access_profiles()
        if self.adapter != "api_key":
            if self.auth.api_key is not None:
                raise ValueError("only the api_key adapter has key fields")
            if self.mcp is not None and any(s.headers for s in self.mcp.servers):
                raise ValueError("only an api_key entry's MCP servers name headers")
            if (
                self.adapter != "oauth"
                and self.cli is not None
                and self.cli.env is not None
            ):
                raise ValueError(
                    "only an api_key or oauth entry's tool takes env templates"
                )
        if self.adapter not in ("oauth", "github") and self.auth.paste:
            raise ValueError(
                "only an oauth or github entry takes a pasted credential in place "
                "of its sign-in"
            )
        if (
            self.auth.paste
            and self.auth.identity is not None
            and self.auth.identity.url is None
        ):
            raise ValueError(
                "a pasted credential is checked with a GET of the identity url: "
                "an entry with paste methods reads its identity from a url"
            )
        if self.flag is not None and self.flag not in KNOWN_FEATURE_FLAGS:
            raise ValueError(f"flag names an unknown feature flag: {self.flag}")
        if self.replaced_by:
            if not self.enabled:
                raise ValueError("only an enabled entry is replaced")
            if len(set(self.replaced_by)) != len(self.replaced_by):
                raise ValueError("replaced_by names an entry twice")
            if self.slug in self.replaced_by:
                raise ValueError("an entry does not replace itself")
        return self

    def _check_access_profiles(self) -> None:
        # A placeholder ships no skill, so it has none for a profile to name.
        if not self.enabled:
            raise ValueError("only an enabled entry has access profiles")
        if self.adapter != "oauth" or self.access is None:
            raise ValueError(
                "only an oauth entry with access levels has access profiles"
            )
        # An unscoped profile names no scopes, so any scope the vendor grants
        # looks changed, and every grant would ask to reconnect.
        if self.access.unscoped:
            raise ValueError("an unscoped entry has no access profiles")
        if self.auth.paste:
            raise ValueError(
                "an entry with access profiles takes no pasted credential: a "
                "pasted connection holds no granted scopes, so a profile would "
                "mark it for reconnecting for good"
            )
        for name, profile in self.access_profiles.items():
            if profile.access.unscoped:
                raise ValueError(f"access profile {name} cannot be unscoped")
            # A grant keeps its level when the server changes profile. A
            # profile whose scopes cannot make a sign-in read-only (Google's
            # drive.file) names the write level alone, and a read connection
            # is then asked to connect again.
            if (profile.access.write is None) != (self.access.write is None) or (
                profile.access.read is not None and self.access.read is None
            ):
                raise ValueError(
                    f"access profile {name} must name the entry's write level, "
                    "and no level the entry lacks"
                )
            if any(
                level is not None and level.scopes is None
                for level in (profile.access.read, profile.access.write)
            ):
                raise ValueError(f"access profile {name}'s levels name OAuth scopes")

    def _check_api_key(self) -> None:
        if self.auth.type != "api_key":
            raise ValueError("the api_key adapter connects with a pasted key")
        if self.auth.oauth is not None or self.auth.identity is not None:
            raise ValueError("an api_key entry has no OAuth client or identity")
        if self.auth.refresh not in (None, "none"):
            raise ValueError("a key is not refreshed: refresh is none")
        if self.mcp is not None and self.cli is not None:
            raise ValueError(
                "an api_key entry's tools are its MCP servers or its command-line "
                "tool, not both"
            )
        if self.enabled and (self.auth.api_key is None or not (self.mcp or self.cli)):
            raise ValueError("an api_key entry needs auth.api_key, and mcp or cli")
        # A key does not expire. With no lifetime it is never handed to an
        # agent; with one, it is handed out only where the server allows keys
        # that never expire (ALLOW_NON_EXPIRING_KEYS), and the session host
        # asks again within that lifetime.
        if self.token is not None and (
            self.token.kind != "pass_through"
            or (
                self.token.max_lifetime is not None
                and self.token.max_lifetime > MINTED_MAX_LIFETIME
            )
        ):
            raise ValueError(
                "a key is handed out as it is, if at all: token is "
                "{ kind: pass_through, max_lifetime: null }, or a lifetime of "
                f"at most {MINTED_MAX_LIFETIME} seconds where a server allows "
                "keys that never expire"
            )
        if self.access is not None:
            raise ValueError("a key reaches whatever its vendor let it: no access")
        if self.mcp is not None and any(s.read_url for s in self.mcp.servers):
            raise ValueError("a key has no read level, so no read_url")
        if self.tools is not None and self.tools.mode != "pass_through":
            raise ValueError("an api_key entry's tools pass through")
        sign_in = self.auth.api_key
        if sign_in is None:
            return
        if self.mcp is not None:
            for server in self.mcp.servers:
                if server.headers is None:
                    raise ValueError(
                        f"MCP server {server.name} names the headers the key goes in"
                    )
                check_templates(
                    fields=sign_in.field_names(),
                    choices=sign_in.choice_names(),
                    patterns=sign_in.pattern_names(),
                    urls=[server.url],
                    values=list(server.headers.values()),
                    where=f"MCP server {server.name}",
                )
        if self.cli is not None:
            if self.cli.env is None:
                raise ValueError("an api_key entry's tool names env templates")
            check_templates(
                fields=sign_in.field_names(),
                choices=sign_in.choice_names(),
                patterns=sign_in.pattern_names(),
                urls=[],
                values=list(self.cli.env.values()),
                where=f"command-line tool {self.cli.name}",
            )

    def _check_github(self) -> None:
        if self.auth.oauth is not None or self.auth.identity is not None:
            raise ValueError(
                "the github adapter takes its client from the GitHub App settings"
            )
        if self.mcp is not None or self.cli is not None:
            raise ValueError(
                "the github adapter has no MCP servers or command-line tool of its own"
            )
        if self.token is not None and self.token.kind != "minted":
            raise ValueError("the github adapter mints its tokens")
        self._check_github_paste()

    def _check_github_paste(self) -> None:
        """GitHub takes one pasted credential, a personal access token, which
        is checked at GitHub's API with the method's headers. Whether it ends
        is what GitHub says of each token, so the method says `vendor`."""
        methods = self.auth.paste
        if not methods:
            return
        if len(methods) != 1 or methods[0].name != "token":
            raise ValueError("the github adapter takes one pasted method: token")
        method = methods[0]
        if len(method.fields) != 1:
            raise ValueError("github's paste method token is one field")
        if method.expires != "vendor":
            raise ValueError(
                "github's paste method token expires: vendor; GitHub says of each "
                "token whether it ends"
            )
        _check_paste_headers(method, set())

    def _check_oauth_tool_env(self, env: Mapping[str, str]) -> None:
        """An oauth entry's tool that takes `env`: its templates name the
        access token, and nothing but it and the instance the entry keeps."""
        oauth = self.auth.oauth
        allowed = {OAUTH_TOKEN_FIELD}
        if oauth is not None and oauth.revocation_domain is not None:
            allowed.add(OAUTH_INSTANCE_FIELD)
        named = {name for value in env.values() for name in template_fields(value)}
        unknown = sorted(named - allowed)
        if unknown:
            raise ValueError(
                f"an oauth entry's tool env names {unknown}, which its token "
                f"does not carry (it has {sorted(allowed)})"
            )
        if OAUTH_TOKEN_FIELD not in named:
            raise ValueError(
                f"an oauth entry's tool env puts {{{OAUTH_TOKEN_FIELD}}} somewhere"
            )
        if self.auth.paste:
            raise ValueError(
                "an oauth entry whose tool takes env has no pasted credential: "
                "its token is the sign-in's, with the fields env names"
            )

    def oauth_tool_fields(self) -> frozenset[str]:
        """The values beside the access token that an oauth entry's tool env
        names, which its token carries as public fields; empty for an entry
        whose token is handed out as it is."""
        if self.adapter != "oauth" or self.cli is None or self.cli.env is None:
            return frozenset()
        named = {
            name for value in self.cli.env.values() for name in template_fields(value)
        }
        return frozenset(named - {OAUTH_TOKEN_FIELD})

    def tool_takes_fields(self) -> bool:
        """Whether an oauth entry's token reaches the session host as fields."""
        return (
            self.adapter == "oauth"
            and self.cli is not None
            and self.cli.env is not None
        )

    def _check_oauth(self) -> None:
        if self.auth.type != "oauth":
            raise ValueError("the oauth adapter signs in with OAuth")
        identity = self.auth.identity
        if identity is not None and identity.mcp_tool is not None and self.mcp is None:
            raise ValueError("an MCP identity needs an MCP server")
        if identity is not None and identity.opaque and self.mcp is None:
            raise ValueError("an opaque identity needs an MCP server")
        if self.mcp is not None and self.cli is not None:
            raise ValueError(
                "an oauth entry's tools are its MCP servers or its command-line "
                "tool, not both"
            )
        if self.cli is not None and self.cli.env is not None:
            self._check_oauth_tool_env(self.cli.env)
        if self.enabled:
            missing = [
                name
                for name, value in (
                    ("auth.oauth", self.auth.oauth),
                    ("auth.identity", self.auth.identity),
                    ("mcp or cli", self.mcp or self.cli),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"an oauth entry needs {', '.join(missing)}")
        oauth = self.auth.oauth
        if (
            oauth is not None
            and oauth.revocation_ends_tokens
            and (self.token is None or self.token.kind != "pass_through")
        ):
            raise ValueError(
                "revocation_ends_tokens is for an entry that passes its token through"
            )
        # The introspection endpoint is the one the authorization server's
        # metadata advertises, so it is found where the others are.
        if (
            self.auth.identity is not None
            and self.auth.identity.introspection
            and (
                self.mcp is None
                or (oauth is not None and oauth.authorization_url is not None)
            )
        ):
            raise ValueError(
                "introspection asks the authorization server an MCP server names, "
                "so the endpoints are discovered"
            )
        # Discovery starts from an MCP server, so without one the catalog names
        # the endpoints, and the client is the operator's.
        if self.mcp is None and oauth is not None:
            if oauth.registration in ("dynamic", "cimd"):
                raise ValueError(
                    "a dynamically registered or CIMD client is found through an MCP "
                    "server, and this entry has none"
                )
            if oauth.authorization_url is None or oauth.revocation_discovered:
                raise ValueError(
                    "an entry without MCP servers names its authorization_url and "
                    "token_url, and its revocation_url where it has one"
                )
        if self.auth.refresh not in (None, "rotating", "reusable"):
            raise ValueError("an oauth sign-in is refreshed: rotating or reusable")
        if self.token is not None and self.token.kind != "pass_through":
            raise ValueError("the oauth adapter passes the owner's token through")
        if self.token is not None and self.token.max_lifetime is None:
            raise ValueError("an OAuth access token expires: name its max_lifetime")
        if self.tools_by_level:
            self._check_listed_oauth_tools()
        if (
            self.mcp is not None
            and any(server.read_url for server in self.mcp.servers)
            and (self.access is None or self.access.write is None)
        ):
            raise ValueError(
                "read_url is what a read grant is given in place of url, for an "
                "entry that also has a write level"
            )
        if self.access is not None and any(
            level is not None and level.scopes is None
            for level in (self.access.read, self.access.write)
        ):
            raise ValueError("an oauth entry's levels name OAuth scopes")
        self._check_oauth_templates()
        self._check_paste()

    def _check_listed_oauth_tools(self) -> None:
        """An OAuth entry lists its tools where the session host can hold a
        grant to them: the vendor's MCP servers, which the host serves to the
        session and calls itself, for a grant that names its level."""
        if self.mcp is None:
            raise ValueError(
                "only an oauth entry's MCP tools can be listed: its session host "
                "serves them, and offers a grant only its level's tools"
            )
        if self.auth.paste:
            raise ValueError(
                "an oauth entry that lists its tools takes no pasted credential: "
                "a grant on a pasted one is on or off, at the credential's level"
            )
        if self.access is None or self.access.read is None or self.access.write is None:
            raise ValueError(
                "an oauth entry that lists its tools names a read and a write level"
            )

    def _check_paste(self) -> None:
        """A pasted credential is checked at, and goes to, the entry's MCP
        servers, in headers naming only its own fields and the choices."""
        methods = self.auth.paste
        if not methods:
            return
        names = [method.name for method in methods]
        if len(set(names)) != len(names):
            raise ValueError("two paste methods share a name")
        if self.mcp is None:
            raise ValueError(
                "a pasted credential is checked at and used through the entry's "
                "MCP servers, and this entry has none"
            )
        oauth = self.auth.oauth
        choices = set() if oauth is None else {field.name for field in oauth.choices}
        for method in methods:
            _check_paste_headers(method, choices)

    def _check_oauth_templates(self) -> None:
        """An OAuth entry's URLs name only its choices, and only as `{name}`."""
        oauth = self.auth.oauth
        choices = set() if oauth is None else {field.name for field in oauth.choices}
        pinned = set() if oauth is None else oauth.pinned_names()
        urls: list[tuple[str, str | None]] = [
            *(
                (f"MCP server {server.name}", url)
                for server in (self.mcp.servers if self.mcp is not None else [])
                for url in (server.url, server.read_url)
            ),
            (
                "the identity call",
                None if self.auth.identity is None else self.auth.identity.url,
            ),
        ]
        if oauth is not None:
            urls += [
                ("the authorization endpoint", oauth.authorization_url),
                ("the token endpoint", oauth.token_url),
                ("the revocation endpoint", oauth.revocation_url),
            ]
        for where, url in urls:
            if url is not None:
                check_templates(
                    fields=choices,
                    choices=choices - pinned,
                    patterns=pinned,
                    urls=[url],
                    values=[],
                    where=where,
                )

    def _oauth_urls(self) -> list[str]:
        """Every URL an OAuth entry renders with its choices."""
        oauth = self.auth.oauth
        identity = self.auth.identity
        urls = [server.url for server in (self.mcp.servers if self.mcp else [])]
        if identity is not None and identity.url is not None:
            urls.append(identity.url)
        if oauth is not None:
            urls += [
                url
                for url in (
                    oauth.authorization_url,
                    oauth.token_url,
                    oauth.revocation_url,
                )
                if url is not None
            ]
        return urls

    def tenant_of(self, choices: Mapping[str, str]) -> str | None:
        """The account an entry's app pins, as people know it: the host of
        the entry's first URL with a pinned choice in its host
        (`acme.example.com`), or else the pinned choices; None for an entry
        whose app pins nothing."""
        oauth = self.auth.oauth
        pinned = set() if oauth is None else oauth.pinned_names()
        if not pinned:
            return None
        for url in self._oauth_urls():
            if any(
                "host" in places
                for name, places in url_placements(url).items()
                if name in pinned
            ):
                host = urlsplit(render(url, choices)).hostname
                assert host is not None
                return host
        assert oauth is not None
        return "/".join(
            choices[field.name] for field in oauth.choices if field.name in pinned
        )

    def checked_pins(self, pins: Mapping[str, Any]) -> dict[str, str]:
        """An app's pinned choices (`settings["choices"]`): exactly the
        entry's pinned ones, each a string that matches its pattern and stays
        where the entry's URLs put it. `ChoicesError` says what does not fit,
        for whoever saves the app."""
        oauth = self.auth.oauth
        fields = (
            {}
            if oauth is None
            else {field.name: field for field in oauth.choices if field.pattern}
        )
        unknown = sorted(set(pins) - set(fields))
        if unknown:
            raise ChoicesError(f"{self.name} has no setting {', '.join(unknown)}.")
        placements: dict[str, set[str]] = {}
        for url in self._oauth_urls():
            for name, places in url_placements(url).items():
                placements.setdefault(name, set()).update(places)
        values: dict[str, str] = {}
        for name, field in fields.items():
            value = pins.get(name)
            if value is None:
                raise ChoicesError(f"Enter the {field.label}.")
            assert field.pattern is not None
            if (
                not isinstance(value, str)
                or not re.fullmatch(field.pattern, value)
                or not fits_placement(value, placements.get(name, set()))
            ):
                raise ChoicesError(
                    f"{field.label} is not in the form {self.name} uses."
                )
            values[name] = value
        return values

    def methods(self) -> list[ConnectionMethod]:
        """The ways a person connects the service: pasted keys for an api_key
        entry; a sign-in, and each credential the entry takes pasted in its
        place (`auth.paste`), for any other. A connection made another way,
        which the entry offered once, must be made again."""
        if self.adapter == "api_key":
            return ["keys"]
        return ["oauth", *(method.name for method in self.auth.paste)]

    @property
    def tools_by_level(self) -> bool:
        """Whether the session host offers each grant only its level's MCP
        tools: by the entry's lists, vendor annotations, or classified tiers."""
        return self.tools is not None and self.tools.mode in (
            "listed",
            "vendor_labels",
            "classified",
        )

    @property
    def uses_vendor_tool_labels(self) -> bool:
        """Whether tool levels consult vendor MCP annotations (optionally
        with catalog overrides)."""
        return self.tools is not None and self.tools.mode in (
            "vendor_labels",
            "classified",
        )

    def classify_tool(
        self, name: str, *, read_only_hint: bool, destructive_hint: bool
    ) -> ToolClass | None:
        """Classify a single MCP tool into `read`, `write`, `destructive`, or
        None (`never` blocked by Switch). Catalog overrides win before vendor
        annotations; an unlabeled tool defaults to `write`."""
        tools = self.tools
        if tools is not None:
            if tools.never and name in tools.never:
                return None
            if tools.mode == "classified":
                if tools.read and name in tools.read:
                    return "read"
                if tools.write and name in tools.write:
                    return "write"
            if tools.destructive and name in tools.destructive:
                return "destructive"
        if read_only_hint:
            return "read"
        if destructive_hint:
            return "destructive"
        return "write"

    def level_tools(self, access: AccessLevel) -> list[str]:
        """Every tool a grant at `access` may be given. None are named while
        the vendor's tools pass through or follow vendor annotations."""
        if (
            self.tools is None
            or self.tools.mode != "listed"
            or self.tools.read is None
            or self.tools.write is None
        ):
            return []
        if access == "read":
            return list(self.tools.read)
        return [*self.tools.read, *self.tools.write]


@dataclass(frozen=True)
class Connection:
    definition: ConnectionDefinition
    skill_files: dict[str, str]


def _load_skill(slug: str, root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    total = 0
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise CatalogError(
                f"Connection {slug} skill contains a symlink: {relative}"
            )
        if path.is_dir():
            continue
        if not path.is_file() or not SKILL_PATH_RE.fullmatch(relative):
            raise CatalogError(
                f"Connection {slug} skill has an unsafe path: {relative}"
            )
        raw = path.read_bytes()
        total += len(raw)
        if total > MAX_SKILL_BYTES:
            raise CatalogError(
                f"Connection {slug} skill exceeds {MAX_SKILL_BYTES} bytes."
            )
        try:
            content = raw.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            raise CatalogError(
                f"Connection {slug} skill file is not UTF-8: {relative}"
            ) from None
        if "\x00" in content:
            raise CatalogError(f"Connection {slug} skill file contains NUL: {relative}")
        lowered = content.lower()
        for phrase in SKILL_FORBIDDEN:
            if phrase.lower() in lowered:
                raise CatalogError(
                    f"Connection {slug} skill file {relative} mentions {phrase!r}. "
                    "A skill describes tasks, tools and limits, never credentials "
                    "or setup."
                )
        files[relative] = content
    if "SKILL.md" not in files:
        raise CatalogError(f"Connection {slug} is enabled but has no skill/SKILL.md.")
    _check_frontmatter(slug, "SKILL.md", files["SKILL.md"])
    return files


def _check_paste_headers(method: PasteMethod, choices: set[str]) -> None:
    """A paste method's headers name only its own fields and `choices`, and
    carry every field it asks for."""
    shared = sorted(method.field_names() & choices)
    if shared:
        raise ValueError(
            f"paste method {method.name} names a field after a choice: "
            f"{', '.join(shared)}"
        )
    check_templates(
        fields=method.field_names() | choices,
        choices=choices,
        patterns=set(),
        urls=[],
        values=list(method.headers.values()),
        where=f"paste method {method.name}'s headers",
    )
    named = {
        name for value in method.headers.values() for name in template_fields(value)
    }
    unused = sorted(method.field_names() - named)
    if unused:
        raise ValueError(
            f"paste method {method.name} asks for fields no header "
            f"carries: {', '.join(unused)}"
        )


def _check_frontmatter(slug: str, relative: str, content: str) -> None:
    """A file sessions are given as the entry's skill names it."""
    match = FRONTMATTER_RE.match(content)
    frontmatter = yaml.safe_load(match.group(1)) if match else None
    if (
        not isinstance(frontmatter, dict)
        or frontmatter.get("name") != slug
        or not isinstance(frontmatter.get("description"), str)
        or not frontmatter["description"]
    ):
        raise CatalogError(
            f"Connection {slug} {relative} needs frontmatter with name: {slug} and a description."
        )


def load_catalog(root: Path) -> dict[str, Connection]:
    catalog: dict[str, Connection] = {}
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or directory.is_symlink():
            raise CatalogError(f"Unexpected catalog entry: {directory.name}")
        allowed = {"connection.yaml", "skill"}
        unexpected = {child.name for child in directory.iterdir()} - allowed
        if unexpected:
            raise CatalogError(
                f"Connection {directory.name} has unexpected files: {sorted(unexpected)}"
            )
        try:
            raw = yaml.safe_load((directory / "connection.yaml").read_text("utf-8"))
            definition = ConnectionDefinition.model_validate(raw)
        except (OSError, yaml.YAMLError, ValidationError) as error:
            raise CatalogError(
                f"Connection {directory.name} is invalid: {error}"
            ) from None
        if definition.slug != directory.name:
            raise CatalogError(
                f"Connection {directory.name} declares a different slug: {definition.slug}"
            )
        skill = directory / "skill"
        if definition.enabled:
            if not skill.is_dir() or skill.is_symlink():
                raise CatalogError(
                    f"Connection {definition.slug} is enabled but has no skill."
                )
            files = _load_skill(definition.slug, skill)
            for name, profile in definition.access_profiles.items():
                if profile.skill not in files:
                    raise CatalogError(
                        f"Connection {definition.slug} access profile {name} names "
                        f"a skill file it does not ship: {profile.skill}"
                    )
                _check_frontmatter(definition.slug, profile.skill, files[profile.skill])
        else:
            if skill.exists():
                raise CatalogError(
                    f"Placeholder connection {definition.slug} must not ship a skill."
                )
            files = {}
        catalog[definition.slug] = Connection(definition, files)
    if not catalog:
        raise CatalogError("The connection catalog is empty.")
    _check_server_names(catalog)
    _check_shared_apps(catalog)
    _check_replacements(catalog)
    return catalog


def _check_shared_apps(catalog: dict[str, Connection]) -> None:
    """An entry that signs in through another's app (`shares_app`) asks the
    same endpoints with the same client, and comes back to the same callback,
    so the operator registers and saves one app for both."""
    for slug, entry in catalog.items():
        oauth = entry.definition.auth.oauth
        if oauth is None or oauth.shares_app is None:
            continue
        owner = catalog.get(oauth.shares_app)
        owner_oauth = None if owner is None else owner.definition.auth.oauth
        if owner is None or owner_oauth is None:
            raise CatalogError(
                f"Connection {slug} shares the app of {oauth.shares_app}, which "
                "is not an OAuth entry in the catalog."
            )
        if owner_oauth.shares_app is not None:
            raise CatalogError(
                f"Connection {slug} shares the app of {oauth.shares_app}, which "
                "shares another's: name that one."
            )
        if not entry.definition.enabled or not owner.definition.enabled:
            raise CatalogError(
                f"Connection {slug} and the entry whose app it shares are enabled."
            )
        if owner.definition.flag not in (None, entry.definition.flag):
            raise CatalogError(
                f"Connection {slug} shares the app of {oauth.shares_app}, which "
                "is offered under another feature flag."
            )
        differs = [
            name
            for name in (
                "registration",
                "client_settings",
                "redirect",
                "authorization_url",
                "token_url",
                "revocation_url",
                "revocation_ends_grant",
                "revocation_ends_tokens",
                "choices",
                "prompt",
                "authorization_params",
                "short_grant",
            )
            if getattr(oauth, name) != getattr(owner_oauth, name)
        ]
        if differs:
            raise CatalogError(
                f"Connection {slug} shares the app of {oauth.shares_app} but "
                f"differs from it in {', '.join(differs)}."
            )


def _check_replacements(catalog: dict[str, Connection]) -> None:
    """The entries that replace another can be connected in its place."""
    for slug, entry in catalog.items():
        for replacement in entry.definition.replaced_by:
            other = catalog.get(replacement)
            if other is None or not other.definition.enabled:
                raise CatalogError(
                    f"Connection {slug} is replaced by {replacement}, which is "
                    "not an enabled entry in the catalog."
                )
            if other.definition.replaced_by:
                raise CatalogError(
                    f"Connection {slug} is replaced by {replacement}, which is "
                    "replaced in turn."
                )


def app_owner(definition: ConnectionDefinition) -> str:
    """The entry whose app `definition` signs in through: the one it shares
    (`shares_app`), else its own. Saved apps, organizations' apps and the
    sign-in callback are kept under that entry's slug."""
    oauth = definition.auth.oauth
    if oauth is not None and oauth.shares_app is not None:
        return oauth.shares_app
    return definition.slug


def app_name(
    catalog: Mapping[str, Connection], definition: ConnectionDefinition
) -> str:
    """What people call the app `definition` signs in through: the owning
    entry's `app_name`, else that entry's own name."""
    owner = catalog[app_owner(definition)].definition
    oauth = owner.auth.oauth
    if oauth is not None and oauth.app_name is not None:
        return oauth.app_name
    return owner.name


def offered_catalog(
    catalog: dict[str, Connection], feature_flags: Mapping[str, bool]
) -> dict[str, Connection]:
    """`catalog` without the entries whose feature flag is off. An entry
    left in is replaced only by entries that are offered too."""
    offered = {
        slug: entry
        for slug, entry in catalog.items()
        if entry.definition.flag is None or feature_flags[entry.definition.flag]
    }
    for slug, entry in offered.items():
        replaced_by = [
            replacement
            for replacement in entry.definition.replaced_by
            if replacement in offered
        ]
        if replaced_by != entry.definition.replaced_by:
            offered[slug] = Connection(
                definition=entry.definition.model_copy(
                    update={"replaced_by": replaced_by}
                ),
                skill_files=entry.skill_files,
            )
    return offered


def apps_in_review(catalog: dict[str, Connection], named: list[str]) -> frozenset[str]:
    """The services in `named` (`SERVICE_APPS_IN_REVIEW`) that sign in
    through an app the server registers at its vendor. A name that is not
    such a service only affects a notice, so it is left out with a warning
    rather than stopping the server."""
    kept: set[str] = set()
    for slug in named:
        entry = catalog.get(slug)
        if entry is None:
            logger.warning(
                "SERVICE_APPS_IN_REVIEW names %s, which is not in the catalog; ignoring it",
                slug,
            )
            continue
        oauth = entry.definition.auth.oauth
        if oauth is None or oauth.registration != "static":
            logger.warning(
                "SERVICE_APPS_IN_REVIEW names %s, which does not sign in through "
                "an app this server registers; ignoring it",
                slug,
            )
            continue
        kept.add(slug)
    return frozenset(kept)


def with_access_profiles(
    catalog: dict[str, Connection], chosen: dict[str, str]
) -> dict[str, Connection]:
    """`catalog` as a server offers it: each entry in `chosen` reaching what
    the access profile it names does, with that profile's skill. An entry
    that signs in through another's app (`shares_app`) and is not named takes
    the profile chosen for that app's entry, where it has one of that name:
    the operator's limit on what the app asks its vendor for holds for all of
    them. A service or profile the catalog does not have stops the server."""
    for slug in chosen:
        if slug not in catalog:
            raise CatalogError(
                f"SERVICE_ACCESS_PROFILES names a service not in the catalog: {slug}"
            )
    inherited = {
        slug: chosen[app_owner(entry.definition)]
        for slug, entry in catalog.items()
        if slug not in chosen
        and app_owner(entry.definition) in chosen
        and chosen[app_owner(entry.definition)] in entry.definition.access_profiles
    }
    offered = dict(catalog)
    for slug, name in {**chosen, **inherited}.items():
        entry = catalog[slug]
        profile = entry.definition.access_profiles.get(name)
        if profile is None:
            known = ", ".join(sorted(entry.definition.access_profiles)) or "none"
            raise CatalogError(
                f"SERVICE_ACCESS_PROFILES names an access profile {slug} does not "
                f"have: {name!r} (it has: {known})"
            )
        offered[slug] = Connection(
            definition=entry.definition.model_copy(update={"access": profile.access}),
            skill_files={
                **entry.skill_files,
                "SKILL.md": entry.skill_files[profile.skill],
            },
        )
    return offered


def session_server_names(definition: ConnectionDefinition) -> list[str]:
    """The names an entry's tools go by in a session, beside `switch`."""
    if definition.mcp is not None:
        return [server.name for server in definition.mcp.servers]
    if definition.cli is not None:
        return [definition.cli.name]
    return []


def _check_server_names(catalog: dict[str, Connection]) -> None:
    """A session is given every granted entry's servers at once, so no two
    entries may name one alike."""
    owners: dict[str, str] = {}
    for slug, entry in catalog.items():
        for name in session_server_names(entry.definition):
            if name in owners:
                raise CatalogError(
                    f"Connections {owners[name]} and {slug} both name a session "
                    f"server {name}."
                )
            owners[name] = slug


CATALOG = load_catalog(CATALOG_ROOT)
