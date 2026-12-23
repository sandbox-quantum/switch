"""Connectors people add themselves: a remote MCP server, beside the catalog.

Someone in a workspace adds an MCP server by its address
(`gateway/custom_connectors.py`); it is kept in `custom_connectors`, and from
then on it is a connector like a catalog entry: listed, connected, granted to
agents and handed out by the credential broker under its slug. The broker
looks entries up by slug, synchronously, in some thirty places, so each
custom connector is given what a catalog entry has, a `Connection` (a
definition and a short skill) and an adapter, and the broker's catalog and
adapters are views (`WithCustom`) that answer a custom slug from here.

Who sees one: a personal connector only the person who added it, a workspace
connector every member, each connecting with their own credentials. Looked
up while a workspace is bound, a connector of another workspace is not
there at all. Being the owner of a personal one is checked against its row
where a connection is made, a grant set or a token issued
(`ServiceBroker._require_usable_row`), not only against this copy.

How it signs in, fixed for its life:

- `oauth`: the server's own discovery (RFC 9728, then RFC 8414), a client
  Core registers there (RFC 7591), PKCE, back through Core's callback. Every
  connection is write; a grant's level follows the server's tool annotations
  (`vendor_labels`), as Stripe's do.
- `api_key`: a key the person pastes, sent in the header the connector names
  with its prefix. A key does not expire, and it is handed to agents
  whatever `ALLOW_NON_EXPIRING_KEYS` says: the person adding the connector
  chose a server that takes one.
- `none`: nothing to send. A connection holds a random value only so that a
  grant has a token to hand out, which goes in no header.

A key or no credential is on or off per grant, as any pasted credential is.

Every process holds every workspace's custom connectors (`CustomConnectors`)
and keeps them current: the process that changes one reloads its workspace
and announces `custom_connector.changed`, every other process reloads that
workspace on hearing it, and every process reloads them all on reconnecting
and every `RECHECK_SECONDS`, so a missed signal costs a delay.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import secrets
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    Identity,
    IssuedToken,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapter,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.api_key import (
    ApiKeyAdapter,
    InvalidKeyError,
    KeyIdentity,
    secret_digest,
)
from switch_core.connections.adapters.oauth import (
    AuthorizationEndpoints,
    OAuthAdapter,
    OAuthClientCredentials,
    SignIn,
    list_mcp_tools,
    read_only,
)
from switch_core.connections.loader import (
    AccessLevel,
    Category,
    Connection,
    ConnectionAuth,
    ConnectionDefinition,
    ConnectionMcp,
    ConnectionTools,
    McpServer,
    TokenPolicy,
)
from switch_core.connections.oauth_clients import (
    RegisteredClient,
    client_name,
    redirect_uris,
)
from switch_core.db.models import CustomConnector
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.custom_connector_store import CustomConnectorStore
from switch_core.db.tenant_lookup import tenants_with_custom_connectors
from switch_core.outbound import OutboundHostUnresolved, OutboundURLRefused
from switch_core.tenant_context import current_tenant_id

if TYPE_CHECKING:
    from mcp.types import Tool

    from switch_core.connections.registry import ClientRegistration
    from switch_core.signals import SignalBus

logger = logging.getLogger(__name__)

CUSTOM_CONNECTOR_CHANGED_SIGNAL = "custom_connector.changed"
SLUG_PREFIX = "custom-"
SLUG_RE = re.compile(r"^custom-[0-9a-f]{8}$")
Audience = Literal["personal", "workspace"]
CustomAuth = Literal["oauth", "api_key", "none"]

MAX_URL_LENGTH = 2048
MAX_ICON_BYTES = 64 * 1024
MAX_PAGE_BYTES = 256 * 1024
ICON_SECONDS = 5.0
# One DNS label, never an internationalized one (`xn--`), which can spell a
# look-alike of another name: the agent host's own rule (`vendorAddressProblem`).
HOST_LABEL_RE = re.compile(r"^(?!xn--)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ICON_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/x-icon", "image/gif"}
)
ICON_ALIASES = {
    "image/vnd.microsoft.icon": "image/x-icon",
    "image/ico": "image/x-icon",
    "image/jpg": "image/jpeg",
}
DATA_URL_RE = re.compile(r"^data:([a-z0-9.+/-]+);base64,([A-Za-z0-9+/]*={0,2})$")
# How long a custom OAuth connector's access token may be handed to agents for:
# the catalog's ceiling for a pass-through token, as Switch cannot measure a
# custom server's lifetime ahead the way each catalog entry's is.
OAUTH_TOKEN_LIFETIME = 7 * 24 * 3600
KEY_TOKEN_LIFETIME = 3600
KEY_FIELD = "api_key"


class CustomConnectorError(ValueError):
    """What a person must change, in a sentence they can act on."""


# ── Checks at the trust boundary ─────────────────────────────────────────────


def address_problem(url: str) -> str | None:
    """Why Switch will not use `url` as an MCP server's address, or None: the
    agent host's rule (HTTPS, the default port, no user, a host name of two
    or more DNS labels and not an IP address), and nothing a session host
    would read as a template."""
    if len(url) > MAX_URL_LENGTH:
        return "The address is too long."
    if any(c.isspace() or c in "{}#" for c in url) or not url.isascii():
        return "The address has spaces, braces, a fragment or characters outside ASCII."
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "The address is not a URL."
    if parts.scheme != "https":
        return "The address must start with https://."
    if port is not None or parts.username is not None or parts.password is not None:
        return "The address may not name a port or a user."
    labels = (parts.hostname or "").split(".")
    if (
        len(labels) < 2
        or not all(HOST_LABEL_RE.fullmatch(label) for label in labels)
        or labels[-1].isdigit()
    ):
        return "The address must use a full domain name such as mcp.example.com, not an IP address or a single-word name like localhost."
    return None


def checked_address(url: str) -> str:
    url = url.strip()
    problem = address_problem(url)
    if problem is not None:
        raise CustomConnectorError(problem)
    return url


def sniffed_image(data: bytes) -> str | None:
    """The raster image type `data` is, by its first bytes, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    return None


def icon_type(claimed: str) -> str:
    claimed = claimed.split(";")[0].strip().lower()
    return ICON_ALIASES.get(claimed, claimed)


def checked_icon(data: bytes, claimed: str) -> tuple[bytes, str]:
    """`data` and its type, once it is a raster image of the claimed type
    no larger than `MAX_ICON_BYTES`."""
    mime = icon_type(claimed)
    if mime not in ICON_TYPES:
        raise CustomConnectorError(
            "The icon must be a PNG, JPEG, WebP, GIF or ICO image."
        )
    if not data or len(data) > MAX_ICON_BYTES:
        raise CustomConnectorError(
            f"The icon must be at most {MAX_ICON_BYTES // 1024} KiB."
        )
    if sniffed_image(data) != mime:
        raise CustomConnectorError(f"The icon is not really a {mime} image.")
    return data, mime


def icon_from_data_url(value: str) -> tuple[bytes, str]:
    """A `data:<type>;base64,...` icon, decoded and checked."""
    match = DATA_URL_RE.fullmatch(value.strip())
    if match is None:
        raise CustomConnectorError("The icon must be a base64 data: URL.")
    if len(match.group(2)) > (MAX_ICON_BYTES * 4) // 3 + 4:
        raise CustomConnectorError(
            f"The icon must be at most {MAX_ICON_BYTES // 1024} KiB."
        )
    try:
        data = base64.b64decode(match.group(2), validate=True)
    except binascii.Error:
        raise CustomConnectorError("The icon's data is not valid base64.") from None
    return checked_icon(data, match.group(1))


def icon_data_url(icon: bytes | None, mime: str | None) -> str | None:
    if icon is None or mime is None:
        return None
    return f"data:{mime};base64,{base64.b64encode(icon).decode()}"


class _IconLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        found = dict(attrs)
        rel = (found.get("rel") or "").lower().split()
        href = found.get("href")
        if "icon" in rel and href:
            self.hrefs.append(href)


async def _read_capped(
    http: httpx.AsyncClient, url: str, limit: int
) -> tuple[bytes, str] | None:
    """The body of a GET of `url` and its content type, or None where it
    fails, is not a 200, or is larger than `limit`."""
    try:
        async with http.stream(
            "GET", url, follow_redirects=True, timeout=ICON_SECONDS
        ) as response:
            if response.status_code != 200:
                return None
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    return None
            return body, response.headers.get("content-type", "")
    except (httpx.HTTPError, OutboundURLRefused):
        return None


async def _icon_at(http: httpx.AsyncClient, url: str) -> tuple[bytes, str] | None:
    fetched = await _read_capped(http, url, MAX_ICON_BYTES)
    if fetched is None:
        return None
    data, content_type = fetched
    sniffed = sniffed_image(data)
    claimed = icon_type(content_type) if content_type else ""
    # Many servers send an icon as octet-stream; any other claim must agree.
    if sniffed is None or claimed not in ("", "application/octet-stream", sniffed):
        return None
    return data, sniffed


async def _icons_of_host(
    http: httpx.AsyncClient, host: str
) -> tuple[bytes, str] | None:
    found = await _icon_at(http, f"https://{host}/favicon.ico")
    if found is not None:
        return found
    page = await _read_capped(http, f"https://{host}/", MAX_PAGE_BYTES)
    if page is None or "html" not in page[1].lower():
        return None
    parser = _IconLinks()
    parser.feed(page[0].decode("utf-8", "replace"))
    for href in parser.hrefs[:4]:
        target = urljoin(f"https://{host}/", href)
        if urlsplit(target).scheme != "https":
            continue
        found = await _icon_at(http, target)
        if found is not None:
            return found
    return None


async def fetch_icon(http: httpx.AsyncClient, url: str) -> tuple[bytes, str] | None:
    """The MCP server's icon, fetched by Core itself through its outbound
    policy, never through a third party: `/favicon.ico` or the page's
    `<link rel=icon>` on its host, then on the parent domain. None where
    neither has a raster icon within `MAX_ICON_BYTES`."""
    host = urlsplit(url).hostname
    if host is None:
        return None
    labels = host.split(".")
    hosts = [host] + ([".".join(labels[1:])] if len(labels) > 2 else [])
    for candidate in hosts:
        found = await _icons_of_host(http, candidate)
        if found is not None:
            return found
    return None


def suggested_name(url: str) -> str:
    """A name for the server from its host: `mcp.example.com` is Example."""
    labels = (urlsplit(url).hostname or "").split(".")
    words = [
        label for label in labels[:-1] if label not in ("mcp", "www", "api", "app")
    ]
    word = words[-1] if words else labels[0]
    return word.replace("-", " ").title()[:64]


def described(result: Any) -> str | None:
    """A description from an MCP `initialize` result: the first paragraph of
    its instructions, else its server's description or title, on one line
    and within the 200 characters a description takes; None where it has none."""
    if not isinstance(result, dict):
        return None
    info = result.get("serverInfo")
    info = info if isinstance(info, dict) else {}
    for found in (
        result.get("instructions"),
        info.get("description"),
        info.get("title"),
    ):
        if not isinstance(found, str):
            continue
        text = " ".join(
            "".join(
                c if c.isprintable() else " " for c in found.strip().split("\n\n")[0]
            ).split()
        )
        if text:
            return text if len(text) <= 200 else text[:199].rstrip() + "\u2026"
    return None


async def _initialize_result(response: httpx.Response, content_type: str) -> Any:
    """The `result` of the JSON-RPC answer in a streamed `initialize`
    response, plain JSON or server-sent events; None where it has none
    within `MAX_PAGE_BYTES`."""
    sse = content_type.startswith("text/event-stream")
    body = b""
    try:
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                return None
            # An event stream may stay open after its answer.
            if sse and (found := _rpc_result(body, sse)) is not None:
                return found
    except httpx.HTTPError:
        return None
    return _rpc_result(body, sse)


def _rpc_result(body: bytes, sse: bool) -> Any:
    text = body.decode("utf-8", "replace")
    messages = (
        [line[5:] for line in text.splitlines() if line.startswith("data:")]
        if sse
        else [text]
    )
    for message in messages:
        try:
            parsed = json.loads(message)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "result" in parsed:
            return parsed["result"]
    return None


# ── What the broker sees ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class CustomEntry:
    """One custom connector as its row says, with its definition and adapter."""

    slug: str
    tenant_id: str
    owner_id: str
    audience: Audience
    url: str
    name: str
    description: str
    category: Category | None
    auth_type: CustomAuth
    header_name: str | None
    header_prefix: str | None
    links: dict[str, str] | None
    icon: bytes | None
    icon_mime: str | None
    created_at: datetime
    updated_at: datetime
    connection: Connection
    adapter: ServiceAdapter

    def visible_to(self, user_id: str) -> bool:
        return self.audience == "workspace" or self.owner_id == user_id

    def headers(self, token: str) -> dict[str, str]:
        """The headers a request to the server carries with a connection's
        token: a bearer, the key in its header, or none."""
        if self.auth_type == "oauth":
            return {"Authorization": f"Bearer {token}"}
        if self.auth_type == "api_key":
            assert self.header_name is not None
            key = json.loads(token)["secret"][KEY_FIELD]
            return {self.header_name: f"{self.header_prefix or ''}{key}"}
        return {}


def _skill(slug: str, name: str, description: str, host: str) -> str:
    summary = json.dumps(
        f"Use for {name} work, through the {name} connection granted to this "
        f"agent: {description}"
    )
    return (
        f"---\nname: {slug}\ndescription: {summary}\n---\n\n"
        f"# {name}\n\n{description}\n\n"
        f"{name} is a connector someone added to this workspace: a remote MCP "
        f"server at {host}. Its tools are served on the `{slug}` MCP server, and "
        "Switch keeps the connection, so there is nothing for you to configure.\n\n"
        "Read each tool's description before calling it. Ask the user before a "
        "tool that changes data, unless they already asked for that change.\n"
    )


def definition_of(
    *,
    slug: str,
    name: str,
    description: str,
    category: str | None,
    url: str,
    auth_type: CustomAuth,
    header_name: str | None,
    header_prefix: str | None,
) -> ConnectionDefinition:
    """What a catalog entry would say for this connector. The catalog asks
    every entry for a category and a description, which a custom connector
    may have neither of; the services list shows the connector's own."""
    common: dict[str, Any] = {
        "slug": slug,
        "name": name,
        "category": category or "Productivity",
        "description": description
        or f"A remote MCP server at {urlsplit(url).hostname or url}"[:200],
        "enabled": True,
    }
    if auth_type == "oauth":
        return ConnectionDefinition.model_validate(
            {
                **common,
                "adapter": "oauth",
                "auth": {
                    "type": "oauth",
                    "refresh": "rotating",
                    "oauth": {
                        "registration": "dynamic",
                        "redirect": ["core"],
                        "revocation_discovered": True,
                    },
                    # Unread: `CustomOAuthAdapter` names the account itself.
                    "identity": {
                        "token_response": True,
                        "account_id": "sub",
                        "label": "sub",
                    },
                },
                "token": {
                    "kind": "pass_through",
                    "max_lifetime": OAUTH_TOKEN_LIFETIME,
                },
                "mcp": {"servers": [{"name": slug, "url": url}]},
                "access": {
                    "unscoped": True,
                    "read": {"scopes": []},
                    "write": {"scopes": []},
                },
                "tools": {"mode": "vendor_labels"},
            }
        )
    if auth_type == "api_key":
        assert header_name is not None
        return ConnectionDefinition.model_validate(
            {
                **common,
                "adapter": "api_key",
                "auth": {
                    "type": "api_key",
                    "refresh": "none",
                    "api_key": {
                        "fields": [
                            {"name": KEY_FIELD, "label": "API key", "secret": True}
                        ],
                        # Unread: `CustomKeyAdapter` lists the server's tools.
                        "identity": {
                            "method": "POST",
                            "url": url,
                            "headers": {
                                header_name: f"{header_prefix or ''}{{{KEY_FIELD}}}"
                            },
                            "body": {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        },
                    },
                },
                "token": {"kind": "pass_through", "max_lifetime": KEY_TOKEN_LIFETIME},
                "mcp": {
                    "servers": [
                        {
                            "name": slug,
                            "url": url,
                            "headers": {
                                header_name: f"{header_prefix or ''}{{{KEY_FIELD}}}"
                            },
                        }
                    ]
                },
                "tools": {"mode": "pass_through"},
            }
        )
    common_checked = ConnectionDefinition.model_validate(
        {
            **common,
            "adapter": "api_key",
            "auth": {"type": "api_key", "refresh": "none"},
            "enabled": False,
        }
    )
    # The catalog's rules ask an api_key entry for a key and a header to put
    # it in; a server that takes no credential has neither, so its entry is
    # built from fields checked above and at the API instead.
    return common_checked.model_copy(
        update={
            "enabled": True,
            "auth": ConnectionAuth.model_construct(
                type="api_key",
                refresh="none",
                oauth=None,
                identity=None,
                api_key=None,
                paste=[],
            ),
            "token": TokenPolicy(kind="pass_through", max_lifetime=KEY_TOKEN_LIFETIME),
            "mcp": ConnectionMcp.model_construct(
                servers=[
                    McpServer.model_construct(
                        name=slug, url=url, read_url=None, headers={}
                    )
                ]
            ),
            "tools": ConnectionTools(mode="pass_through"),
        }
    )


def keyless(definition: ConnectionDefinition) -> bool:
    """Whether `definition` is a custom connector that takes no credential."""
    return definition.adapter == "api_key" and definition.auth.api_key is None


class CustomOAuthAdapter(OAuthAdapter):
    """A custom connector's sign-in. Nothing generic says whose account a
    sign-in is, so it is named for the connector, and the broker keys the
    connection to the person who made it."""

    async def identify_sign_in(
        self, signed_in: SignIn, choices: Mapping[str, str]
    ) -> Identity:
        return Identity(self._definition.slug, self._name)

    async def identify(self, access_token: str, choices: Mapping[str, str]) -> Identity:
        return Identity(self._definition.slug, self._name)

    async def revoke_connection(self, secret: ConnectionSecret, method: str) -> bool:
        if method == "oauth" and (await self.endpoints({})).revocation is None:
            raise ConnectionNotRevocable(
                f"{self._name} gives Switch no way to end a sign-in. Remove "
                f"Switch's access in {self._name} if it should stop working."
            )
        return await super().revoke_connection(secret, method)


class CustomKeyAdapter(ApiKeyAdapter):
    """A custom connector's key, checked by listing the server's tools with it."""

    def __init__(
        self, definition: ConnectionDefinition, http: httpx.AsyncClient, url: str
    ) -> None:
        super().__init__(definition, http)
        server = definition.mcp.servers[0] if definition.mcp is not None else None
        assert server is not None and server.headers is not None
        self._url = url
        self._header, self._template = next(iter(server.headers.items()))

    async def identify(self, values: dict[str, str]) -> KeyIdentity:
        try:
            await list_mcp_tools(
                self._http,
                self._name,
                self._url,
                {self._header: self._template.replace("{api_key}", values[KEY_FIELD])},
            )
        except ReauthorizationRequiredError as error:
            raise InvalidKeyError(
                f"{error} Check that the key is right and still active."
            ) from None
        except ServiceUnavailableError:
            raise
        except ServiceAdapterError as error:
            raise InvalidKeyError(str(error)) from None
        return KeyIdentity(secret_digest([values[KEY_FIELD]]), f"{self._name} key")


class KeylessAdapter:
    """A custom connector that takes no credential: nothing is refreshed,
    checked or revoked, and the token handed out goes in no header."""

    can_issue = True
    read_only = False

    def __init__(self, name: str) -> None:
        self._name = name

    def current_client_id(self, choices: Mapping[str, str]) -> str | None:
        return None

    async def refresh(self, secret: ConnectionSecret) -> ConnectionSecret:
        raise ServiceAdapterError(f"{self._name} has no sign-in to refresh.")

    async def check_grant(
        self, access_token: str, request: IssueRequest
    ) -> dict[str, Any]:
        if request.resources:
            raise ServiceAdapterError(
                f"A {self._name} grant reaches the whole server; it names no resources."
            )
        return {}

    async def issue(self, access: AccessToken, request: IssueRequest) -> IssuedToken:
        return IssuedToken(
            access.token,
            access.expires_at,
            {},
            revocable=False,
            reach=request.reach,
            withheld=[],
        )

    async def revoke_issued(self, token: str) -> None:
        raise ServiceAdapterError(f"{self._name} hands out nothing to revoke.")

    async def revoke_connection(self, secret: ConnectionSecret, method: str) -> bool:
        return False

    def summary(
        self, agent_name: str, access: AccessLevel, resources: dict[str, Any]
    ) -> str:
        return f"{agent_name} uses {self._name}, which needs no sign-in."


def keyless_secret() -> ConnectionSecret:
    """What a connection to a server that takes no credential stores."""
    return ConnectionSecret({"access_token": secrets.token_urlsafe(24)})


class _NoClient:
    """For finding a server's endpoints only: it signs nobody in."""

    def known_client_id(self, choice: str) -> str | None:
        return None

    async def credentials(
        self, endpoints: AuthorizationEndpoints, choice: str
    ) -> OAuthClientCredentials:
        raise ServiceAdapterError("Switch is only looking at this server.")


def _tool_view(tool: Tool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description or "",
        "changes_data": not read_only(tool),
    }


# ── Every process's copy ─────────────────────────────────────────────────────


class CustomConnectors:
    """Every workspace's custom connectors, as this process uses them."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        registration: ClientRegistration,
    ) -> None:
        self._session_factory = session_factory
        self._http = http
        self._registration = registration
        self._store = CustomConnectorStore()
        self._entries: dict[tuple[str, str], CustomEntry] = {}
        self._bus: SignalBus | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        """How Core reaches the servers: held to the outbound policy."""
        return self._http

    @property
    def public_url(self) -> str | None:
        return self._registration.public_url

    def get(self, slug: str) -> CustomEntry | None:
        """The connector `slug`, or None where there is none, or it is in
        another workspace than the one bound."""
        bound = current_tenant_id()
        if bound is not None:
            return self._entries.get((bound, slug))
        return next(
            (
                entry
                for (_, entry_slug), entry in self._entries.items()
                if entry_slug == slug
            ),
            None,
        )

    def slugs(self) -> list[str]:
        """The slugs `get` answers, in the bound workspace, or all of them."""
        bound = current_tenant_id()
        return list(
            dict.fromkeys(
                slug
                for (tenant_id, slug) in self._entries
                if bound is None or tenant_id == bound
            )
        )

    def visible_to(self, user_id: str) -> list[CustomEntry]:
        """The bound workspace's connectors `user_id` may see, oldest first."""
        return sorted(
            (
                entry
                for slug in self.slugs()
                if (entry := self.get(slug)) is not None and entry.visible_to(user_id)
            ),
            key=lambda entry: (entry.created_at, entry.slug),
        )

    # ── Building ─────────────────────────────────────────────────────────────

    def _build(self, row: CustomConnector) -> CustomEntry:
        auth: CustomAuth = row.auth_type  # type: ignore[assignment]
        definition = definition_of(
            slug=row.slug,
            name=row.name,
            description=row.description,
            category=row.category,
            url=row.url,
            auth_type=auth,
            header_name=row.header_name,
            header_prefix=row.header_prefix,
        )
        connection = Connection(
            definition,
            {
                "SKILL.md": _skill(
                    row.slug,
                    row.name,
                    definition.description,
                    urlsplit(row.url).hostname or row.url,
                )
            },
        )
        return CustomEntry(
            slug=row.slug,
            tenant_id=row.tenant_id,
            owner_id=row.owner_id,
            audience=row.audience,  # type: ignore[arg-type]
            url=row.url,
            name=row.name,
            description=row.description,
            category=row.category,  # type: ignore[arg-type]
            auth_type=auth,
            header_name=row.header_name,
            header_prefix=row.header_prefix,
            links=None if row.links is None else dict(row.links),
            icon=row.icon,
            icon_mime=row.icon_mime,
            created_at=row.created_at,
            updated_at=row.updated_at,
            connection=connection,
            adapter=self._adapter(definition, row.url),
        )

    def _adapter(self, definition: ConnectionDefinition, url: str) -> ServiceAdapter:
        if definition.adapter == "oauth":
            return self._oauth_adapter(definition)
        if keyless(definition):
            return KeylessAdapter(definition.name)
        return CustomKeyAdapter(definition, self._http, url)

    def _oauth_adapter(self, definition: ConnectionDefinition) -> CustomOAuthAdapter:
        registration = self._registration
        oauth = definition.auth.oauth
        assert oauth is not None
        uris = redirect_uris(
            definition.slug, oauth.redirect, registration.public_url, None
        )
        if not uris:
            raise CustomConnectorError(
                "This server has no public address (GATEWAY_PUBLIC_URL), so a "
                "connector that signs in cannot come back to it. Ask the "
                "server's operator."
            )
        return CustomOAuthAdapter(
            definition,
            RegisteredClient(
                service=definition.slug,
                name=definition.name,
                session_factory=registration.session_factory,
                keyring=registration.keyring,
                http=self._http,
                client_name=client_name(
                    registration.public_url, registration.server_name
                ),
                redirect_uris=uris,
                scopes=[],
            ),
            self._http,
        )

    # ── Loading ──────────────────────────────────────────────────────────────

    async def load_all(self) -> None:
        """Read every workspace's connectors again, and forget those gone."""
        tenants = await tenants_with_custom_connectors(self._session_factory)
        for tenant_id in tenants:
            await self.reload(tenant_id)
        for key in [key for key in self._entries if key[0] not in tenants]:
            del self._entries[key]

    async def reload(self, tenant_id: str) -> None:
        """Read `tenant_id`'s connectors again. One whose row did not change
        keeps its adapter, and what that adapter learned (the server's
        endpoints, the client registered there). One that cannot be built is
        left out, with an error logged, rather than stopping the rest."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            rows = [
                row
                for row in await self._store.list_all(session)
                if row.tenant_id == tenant_id
            ]
            await session.commit()
        fresh: dict[tuple[str, str], CustomEntry] = {}
        for row in rows:
            key = (tenant_id, row.slug)
            kept = self._entries.get(key)
            if kept is not None and kept.updated_at == row.updated_at:
                fresh[key] = kept
                continue
            try:
                fresh[key] = self._build(row)
            except Exception:
                logger.exception(
                    "Custom connector %s in workspace %s could not be built",
                    row.slug,
                    tenant_id,
                )
        for key in [
            key for key in self._entries if key[0] == tenant_id and key not in fresh
        ]:
            del self._entries[key]
        self._entries.update(fresh)

    def check(self, row: CustomConnector) -> None:
        """Raise `CustomConnectorError` where `row` could not be used here."""
        self._build(row)

    async def register(self, row: CustomConnector) -> None:
        """Register Switch at the server of `row`, a connector that signs in,
        and store the client its sign-ins then go through. Raises
        `ServiceAdapterError` where the server refuses or cannot be reached."""
        adapter = self._build(row).adapter
        assert isinstance(adapter, CustomOAuthAdapter)
        await adapter.client_id({})

    # ── Every process ────────────────────────────────────────────────────────

    def use_signals(self, bus: SignalBus) -> None:
        self._bus = bus
        owed = bus.pending_work("custom connectors", self.reload)
        bus.handle(
            CUSTOM_CONNECTOR_CHANGED_SIGNAL,
            lambda signal: owed.add(signal["tenant_id"]),
        )
        bus.on_resync(self.load_all)
        bus.on_recheck(self.load_all)

    async def changed(self, tenant_id: str) -> None:
        """After a change to `tenant_id`'s connectors has committed: use it
        here at once, and tell every other process."""
        await self.reload(tenant_id)
        if self._bus is not None:
            self._bus.publish(CUSTOM_CONNECTOR_CHANGED_SIGNAL, tenant_id=tenant_id)

    # ── Asking a server ──────────────────────────────────────────────────────

    async def tools(self, name: str, url: str, headers: dict[str, str]) -> list[dict]:
        """The server's tools, each with whether it changes data."""
        return [
            _tool_view(tool)
            for tool in await list_mcp_tools(self._http, name, url, headers)
        ]

    async def sign_in_endpoints(self, name: str, url: str) -> AuthorizationEndpoints:
        """The server's OAuth endpoints, as a sign-in would find them."""
        definition = definition_of(
            slug=f"{SLUG_PREFIX}00000000",
            name=name,
            description=name,
            category="Productivity",
            url=url,
            auth_type="oauth",
            header_name=None,
            header_prefix=None,
        )
        return await OAuthAdapter(definition, _NoClient(), self._http).endpoints({})

    async def detect(self, url: str) -> tuple[CustomAuth | None, str | None]:
        """How the server signs in, where it says: `oauth` where it points
        to its OAuth metadata, `none` where an MCP `initialize` succeeds
        without credentials; None where it cannot be told. With it, how the
        server describes itself in that `initialize`, or None."""
        response = await self._send(
            self._http.build_request(
                "POST",
                url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "switch", "version": "1.0.0"},
                    },
                },
                headers={"Accept": "application/json, text/event-stream"},
            )
        )
        status = response.status_code
        content_type = response.headers.get("content-type", "")
        authenticate = response.headers.get("www-authenticate", "")
        answered = status == 200 and content_type.startswith(
            ("application/json", "text/event-stream")
        )
        try:
            result = (
                await _initialize_result(response, content_type) if answered else None
            )
        finally:
            await response.aclose()
        if status in (404, 405, 410):
            raise CustomConnectorError(
                f"No connector answers at this address (HTTP {status}). "
                "Check the address."
            )
        if answered:
            return "none", None if result is None else described(result)
        if status != 401:
            return None, None
        if "resource_metadata=" in authenticate:
            return "oauth", None
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        for candidate in dict.fromkeys(
            [
                f"https://{parts.netloc}/.well-known/oauth-protected-resource{path}",
                f"https://{parts.netloc}/.well-known/oauth-protected-resource",
            ]
        ):
            fetched = await _read_capped(self._http, candidate, MAX_PAGE_BYTES)
            if fetched is None:
                continue
            try:
                body = json.loads(fetched[0])
            except ValueError:
                continue
            if isinstance(body, dict) and body.get("authorization_servers"):
                return "oauth", None
        return None, None

    async def _send(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._http.send(request, follow_redirects=False, stream=True)
        except OutboundURLRefused as error:
            if isinstance(error, OutboundHostUnresolved):
                raise CustomConnectorError(
                    "Switch could not find this address. Check it."
                ) from None
            raise CustomConnectorError(
                "This address is not allowed by this server's outbound policy. "
                "Ask the server's operator to allow it."
            ) from None
        except httpx.HTTPError:
            raise CustomConnectorError(
                "Switch could not reach this address. Check it, and try again."
            ) from None


# ── The broker's catalog and adapters, with every custom connector ───────────


class WithCustom[V](MutableMapping[str, V]):
    """A dict of the catalog's, answering a custom slug from `custom` as
    well. Writes go to the dict: custom connectors change in the database."""

    def __init__(
        self,
        own: MutableMapping[str, V],
        custom: CustomConnectors,
        pick: Callable[[CustomEntry], V],
    ) -> None:
        self.own = own
        self._custom = custom
        self._pick = pick

    def __getitem__(self, slug: str) -> V:
        if slug in self.own:
            return self.own[slug]
        entry = self._custom.get(slug)
        if entry is None:
            raise KeyError(slug)
        return self._pick(entry)

    def __iter__(self) -> Iterator[str]:
        yield from self.own
        yield from self._custom.slugs()

    def __len__(self) -> int:
        return len(self.own) + len(self._custom.slugs())

    def __setitem__(self, slug: str, value: V) -> None:
        self.own[slug] = value

    def __delitem__(self, slug: str) -> None:
        del self.own[slug]
