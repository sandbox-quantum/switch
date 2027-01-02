"""A vendor reached over OAuth.

Any catalog entry with `adapter: oauth`: the person signs in to the
vendor with OAuth (PKCE, the code exchanged by Core), Core keeps the sign-in
fresh, and an agent granted the service is handed the owner's own access
token, which its session uses to call the vendor's MCP servers or to run the
vendor's command-line tool. That token can be neither narrowed nor revoked per
agent, so the grant is the whole connection's consent, and a token handed out
is never `revocable`.

The OAuth endpoints are the catalog's, or discovered from the first MCP
server as the MCP authorization spec describes: its protected-resource
metadata (RFC 9728) names the authorization server, whose metadata
(RFC 8414) names the endpoints. The OAuth client is the operator's
(`StaticClient`) or one Core registered at the vendor.

An entry that asks for choices before its sign-in (`auth.oauth.choices`, a
vendor's site) has its URLs rendered with them: a sign-in's from its flow,
and a connection's from its secret, which keeps the choices it was made
with, so a refresh or a revocation calls the site the sign-in was made at.

An entry may also take a credential the person pastes in place of signing in
(`auth.paste`: a token, or keys). It is checked with an MCP `initialize` at
the entry's first MCP server, with the method's headers, when it is pasted
and each time it is handed out; it is named by the entry's identity call
where that answers, and is neither refreshed nor revoked: its vendor ends it.
The connection's secret holds it as a session host is handed it,
`{"secret": {fields}, "public": {choices}}`, beside the method and choices.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import quote, urlencode, urlsplit

import httpx
from fastmcp import Client
from fastmcp.client.logging import LogMessage
from fastmcp.client.transports import StreamableHttpTransport
from mcp.shared.exceptions import McpError
from mcp.types import (
    CONNECTION_CLOSED,
    INVALID_PARAMS,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ClientRequest,
    TextContent,
    Tool,
)

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    Identity,
    IssuedToken,
    IssueRequest,
    Pasted,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
    ToolAnnotation,
)
from switch_core.connections.adapters.api_key import (
    checked_fields,
    credential_token,
    secret_digest,
)
from switch_core.connections.loader import (
    AccessLevel,
    ChoicesError,
    ConnectionDefinition,
    PasteExpiry,
    PasteMethod,
    choice_key,
    render,
)
from switch_core.logging_context import (
    MCP_IDENTITY_DIAGNOSTICS,
    McpIdentityDiagnosticFilter,
)
from switch_core.outbound import (
    GuardedAsyncClient,
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
    guarded_transport,
)

MAX_METADATA_BYTES = 64 * 1024
# The MCP identity call's limits: its whole time, the bytes of one response
# and of all of them, the tools/list pages it reads, and the tool's result.
MCP_IDENTITY_SECONDS: float = 15
MCP_RESPONSE_BYTES = 1024 * 1024
MCP_IDENTITY_BYTES = 4 * 1024 * 1024
MCP_TOOL_PAGES = 20
MCP_RESULT_BYTES = 64 * 1024
# An identity answer can carry the account's roles and permissions (Datadog's
# current_user does), so it may be far larger than metadata or a token answer.
MAX_IDENTITY_BYTES = 1024 * 1024

# How a client's secret goes with a token or revocation request (RFC 8414's
# names): in the form body, or as HTTP Basic.
ClientAuthentication = Literal["client_secret_post", "client_secret_basic"]

McpIdentityReason = Literal[
    "tool_not_found",
    "not_read_only",
    "needs_arguments",
    "tool_error",
    "bad_result",
    "protocol_error",
]

_MCP_IDENTITY_FAILURES: dict[McpIdentityReason, str] = {
    "tool_not_found": "the server lists no single tool with the catalog's name",
    "not_read_only": "the identity tool is not marked read-only",
    "needs_arguments": "the identity tool needs arguments",
    "tool_error": "the identity tool returned an error",
    "bad_result": "the server's answer is too large or is not one JSON object",
    "protocol_error": "the server's answer is not valid MCP",
}


class McpIdentityError(ServiceAdapterError):
    """MCP identity failed for one reason from a fixed set. The message is
    fixed text, because vendor text can hold account data or credentials."""

    def __init__(self, service: str, reason: McpIdentityReason) -> None:
        super().__init__(
            f"{service} could not identify the account through MCP: "
            f"{_MCP_IDENTITY_FAILURES[reason]} ({reason})."
        )
        self.reason: McpIdentityReason = reason


# The root handler's filter (`logging_config.py`) sees only what reaches
# root. `fastmcp.client.client` stops at the `fastmcp` logger, which does not
# propagate and has its own handlers, so it needs this filter.
# `mcp.client.streamable_http` reaches root; its filter covers handlers Core
# did not install, such as pytest's `caplog`.
for _sdk_logger in ("mcp.client.streamable_http", "fastmcp.client.client"):
    logging.getLogger(_sdk_logger).addFilter(McpIdentityDiagnosticFilter())


@dataclass(frozen=True)
class OAuthClientCredentials:
    """Core's OAuth client at the vendor. A public client has no secret."""

    client_id: str
    client_secret: str | None = field(repr=False)
    # How the secret goes, where the client's registration says; None to send
    # it as the vendor's endpoints take it.
    authentication: ClientAuthentication | None
    # The choices the app holding a static client pins (the account it was
    # made in: `OAuthClient.pinned_names`), each already checked against the
    # entry; none for any other client.
    pinned_choices: Mapping[str, str]


@dataclass(frozen=True)
class AuthorizationEndpoints:
    authorization: str
    token: str
    # Where a client registers itself (RFC 7591), where the vendor offers it.
    registration: str | None
    # Where a sign-in is revoked (RFC 7009), as the metadata advertises it.
    revocation: str | None
    # Where a token is introspected (RFC 7662), as the metadata advertises it.
    introspection: str | None
    # The resource the MCP server's metadata names (its URL where it names
    # none), sent as the `resource` of every authorization and token request
    # (RFC 8707). None where the catalog names the endpoints, or where it
    # says to omit it.
    resource: str | None
    client_authentication: ClientAuthentication
    # Whether the authorization server advertises Client ID Metadata Document
    # support (`client_id_metadata_document_supported: true`).
    cimd_supported: bool = False


def client_fields(
    endpoints: AuthorizationEndpoints, client: OAuthClientCredentials
) -> tuple[dict[str, str], dict[str, str]]:
    """The form fields and headers a request to the token, revocation or
    introspection endpoint identifies the client with."""
    form = {"client_id": client.client_id}
    if client.client_secret is None:
        return form, {}
    authentication = client.authentication or endpoints.client_authentication
    if authentication == "client_secret_basic":
        # Each half form-urlencoded first (RFC 6749 §2.3.1).
        pair = f"{quote(client.client_id, safe='')}:{quote(client.client_secret, safe='')}".encode()
        return form, {"Authorization": f"Basic {base64.b64encode(pair).decode()}"}
    return {**form, "client_secret": client.client_secret}, {}


class ClientSource(Protocol):
    """Where the adapter has its OAuth client from, for each choice (the
    entry's choices as `choice_key` writes them, empty for none)."""

    def known_client_id(self, choice: str) -> str | None:
        """The client's id where it is already known, without asking anyone."""
        ...

    async def credentials(
        self, endpoints: AuthorizationEndpoints, choice: str
    ) -> OAuthClientCredentials: ...


@dataclass(frozen=True)
class StaticClient:
    """A client the operator registered, from its settings file: the one
    client for every choice."""

    client: OAuthClientCredentials

    def known_client_id(self, choice: str) -> str | None:
        return self.client.client_id

    async def credentials(
        self, endpoints: AuthorizationEndpoints, choice: str
    ) -> OAuthClientCredentials:
        return self.client


@dataclass(frozen=True)
class SignIn:
    """What an authorization code was exchanged for, and through which client."""

    secret: ConnectionSecret
    granted_scopes: list[str]
    client_id: str
    # Only what names the user in the token response, for an entry that reads
    # it there (`identity.token_response`); empty for any other.
    answer: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class TokenAnswer:
    body: dict[str, Any]
    client_id: str


def credential_words(method: str) -> tuple[str, str]:
    """A pasted credential as a sentence names it (`token` or `keys`), and
    the pronoun that stands for it."""
    return ("token", "it") if method == "token" else ("keys", "them")


def s256(verifier: str) -> str:
    """The PKCE challenge for `verifier` (RFC 7636, S256)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _https(url: object, what: str) -> str:
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        valid = (
            parts is not None
            and parts.scheme == "https"
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
        )
    except ValueError:
        valid = False
    if not valid:
        raise ServiceAdapterError(f"The vendor's {what} is not an https URL.")
    assert isinstance(url, str)
    return url


def _same_origin(first: str, second: str) -> bool:
    try:
        origins = [
            (
                parts.scheme.lower(),
                parts.hostname,
                443 if parts.port is None else parts.port,
            )
            for parts in (urlsplit(first), urlsplit(second))
        ]
    except ValueError:
        return False
    return origins[0] == origins[1]


def _resource_covers(resource: str, url: str) -> bool:
    """Whether `resource` is the MCP server at `url` or a parent path of it
    on the same origin.

    RFC 9728 §3.3 wants an exact match for metadata found through
    WWW-Authenticate, but Airtable advertises its origin for its `/mcp`
    server. So this takes the same origin, and the MCP Python SDK's path
    rule: a prefix on a segment boundary. A live test on 2026-11-09 showed that
    Airtable ignores `resource`, so the origin works for it.

    RFC 8707 forbids a fragment, and Core takes no query either.
    """
    if "?" in resource or "#" in resource or not _same_origin(resource, url):
        return False
    advertised = urlsplit(resource)
    server = urlsplit(url)
    return f"{server.path.rstrip('/')}/".startswith(f"{advertised.path.rstrip('/')}/")


class _BudgetExceeded(Exception):
    def __init__(self) -> None:
        super().__init__("The MCP identity call read more than its byte budget.")


@dataclass
class _McpBudget:
    """The bytes the MCP identity call may read, per response and in total."""

    per_response: int
    total: int
    deadline: asyncio.Timeout
    used: int = 0
    tripped: bool = False

    def trip(self) -> None:
        # The first trip ends the call; the deadline cannot move after that.
        if self.tripped:
            return
        self.tripped = True
        # The SDK swallows a read error in its task group and waits for an
        # answer that never comes, so the call ends now instead.
        self.deadline.reschedule(asyncio.get_running_loop().time())


class _BudgetStream(httpx.AsyncByteStream):
    def __init__(self, inner: httpx.AsyncByteStream, budget: _McpBudget) -> None:
        self._inner = inner
        self._budget = budget
        self._seen = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            self._seen += len(chunk)
            self._budget.used += len(chunk)
            if (
                self._seen > self._budget.per_response
                or self._budget.used > self._budget.total
            ):
                self._budget.trip()
                raise _BudgetExceeded()
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _BudgetTransport(httpx.AsyncBaseTransport):
    """Counts the bytes of each response as they arrive, JSON or SSE."""

    def __init__(self, inner: httpx.AsyncBaseTransport, budget: _McpBudget) -> None:
        self._inner = inner
        self._budget = budget

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        if request.method == "POST" and response.status_code == 404:
            # The SDK reads a 404 as an ended session and drops the status,
            # so it is raised here the way the SDK raises any other 4xx.
            await response.aclose()
            raise httpx.HTTPStatusError("Not Found", request=request, response=response)
        # Compressed bytes do not bound the decoded size.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            self._budget.trip()
            raise _BudgetExceeded()
        assert isinstance(response.stream, httpx.AsyncByteStream)
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_BudgetStream(response.stream, self._budget),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _mcp_http_client(
    *,
    budget: _McpBudget,
    policy: OutboundPolicy,
    verify: bool,
    headers: dict[str, str] | None,
    auth: httpx.Auth | None,
    follow_redirects: bool,
    timeout: httpx.Timeout,
) -> httpx.AsyncClient:
    """The identity call's own client and transport, held to the shared
    client's policy. Closing it never closes the shared client's transport.
    Redirects are not followed, whatever the SDK asks."""
    return httpx.AsyncClient(
        headers={**(headers or {}), "Accept-Encoding": "identity"},
        auth=auth,
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        transport=_BudgetTransport(guarded_transport(policy, verify=verify), budget),
    )


async def _drop_vendor_log(message: LogMessage) -> None:
    # A vendor's log notification is its own text, which Core never logs.
    return None


def _leaves(error: BaseException) -> Iterator[BaseException]:
    """The exceptions in `error`, with every exception group opened and
    every explicit cause followed: fastmcp raises a connect failure as a
    RuntimeError from the transport's error."""
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        else:
            yield current
        if current.__cause__ is not None:
            pending.append(current.__cause__)


def _accepts_arguments(schema: object, names: list[str]) -> bool:
    """Whether a tool's input schema takes string arguments of these names
    and needs no other: an object schema that declares each name, with no
    type or type `string`, and requires no other property. Nothing else is
    read, so a vendor's schema costs no work: a JSON Schema validator can
    spend minutes of CPU time on a small hostile schema. A tool that still
    refuses the arguments fails loudly when called (`tool_error`)."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    required = schema.get("required", [])
    # Compared by equality, not hashed: a vendor's entry can be any JSON.
    if not isinstance(required, list) or any(name not in names for name in required):
        return False
    if not names:
        return True
    properties = schema.get("properties")
    return isinstance(properties, dict) and all(
        isinstance(properties.get(name), dict)
        and properties[name].get("type", "string") == "string"
        for name in names
    )


def _identity_body(result: CallToolResult) -> dict[str, Any] | None:
    """The one JSON object an identity tool returned, or None."""
    if result.structuredContent is not None:
        return result.structuredContent
    if len(result.content) != 1 or not isinstance(result.content[0], TextContent):
        return None
    try:
        body = json.loads(result.content[0].text)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


class _NotOneEntry(Exception):
    """A list an identity path indexes that does not hold exactly one entry."""

    def __init__(self, count: int) -> None:
        super().__init__(count)
        self.count = count


def _path_value(document: Any, path: str) -> Any:
    """The value at a dotted path. A `0` indexes a list, which must hold
    exactly one entry: an answer naming several accounts names none."""
    value = document
    for part in path.split("."):
        if isinstance(value, list) and part.isdigit():
            if len(value) != 1:
                raise _NotOneEntry(len(value))
            value = value[0]
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


async def _all_tools(client: Client, name: str) -> list[Tool]:
    """Every tool the server lists. Paged here, not by the SDK, which
    stops quietly on a repeated cursor and reads any number of pages."""
    tools: list[Tool] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(MCP_TOOL_PAGES):
        page = await client.list_tools_mcp(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools
        if cursor in seen:
            raise McpIdentityError(name, "bad_result")
        seen.add(cursor)
    raise McpIdentityError(name, "bad_result")


def read_only(tool: Tool) -> bool:
    """Whether the server annotates `tool` read-only (`readOnlyHint: true`)."""
    return tool.annotations is not None and tool.annotations.readOnlyHint is True


async def list_mcp_tools(
    http: httpx.AsyncClient, name: str, mcp_url: str, headers: dict[str, str]
) -> list[Tool]:
    """Every tool the MCP server at `mcp_url` lists, asked with `headers`,
    under the identity call's limits and `http`'s outbound policy. Nothing is
    called. A failure is raised with fixed text, as a refusal of the
    credentials (`ReauthorizationRequiredError`), an unreachable server
    (`ServiceUnavailableError`) or anything else: the SDK's exceptions hold
    the server's text and the request's headers, so only the error's type
    is logged."""
    if not isinstance(http, GuardedAsyncClient):
        raise ServiceAdapterError(
            f"Switch did not read {name}'s tools: Core's HTTP client is not "
            "held to its outbound policy."
        )
    deadline = asyncio.timeout(MCP_IDENTITY_SECONDS)
    budget = _McpBudget(MCP_RESPONSE_BYTES, MCP_IDENTITY_BYTES, deadline)
    tools: list[Tool] | None = None
    failure: BaseException | None = None
    try:
        async with deadline:
            transport = StreamableHttpTransport(
                mcp_url,
                headers=headers,
                httpx_client_factory=functools.partial(
                    _mcp_http_client,
                    budget=budget,
                    policy=http.policy,
                    verify=http.verify,
                ),
            )
            async with Client(
                transport,
                timeout=MCP_IDENTITY_SECONDS,
                init_timeout=MCP_IDENTITY_SECONDS,
                log_handler=_drop_vendor_log,
            ) as client:
                tools = await _all_tools(client, name)
    except Exception as error:
        failure = error
    except BaseExceptionGroup as group:
        if not (budget.tripped or deadline.expired()):
            raise
        failure = group
    if tools is not None:
        return tools
    logging.getLogger(__name__).warning(
        "Reading %s's MCP tools failed: %s", name, type(failure).__name__
    )
    raise _tools_failure(name, failure, budget)


def _tools_failure(
    name: str, failure: BaseException | None, budget: _McpBudget
) -> ServiceAdapterError:
    """A new error, of fixed text, for what failed in listing tools."""
    leaves = [] if failure is None else list(_leaves(failure))
    for leaf in leaves:
        if isinstance(leaf, httpx.HTTPStatusError) and leaf.response.status_code in (
            401,
            403,
        ):
            return ReauthorizationRequiredError(
                f"{name} refused the request (HTTP {leaf.response.status_code})."
            )
    for leaf in leaves:
        if isinstance(leaf, OutboundURLRefused) and not isinstance(
            leaf, OutboundHostUnresolved
        ):
            return ServiceAdapterError(
                f"{name}'s address is not allowed by this server's outbound policy."
            )
    if budget.deadline.expired() or any(
        isinstance(leaf, (TimeoutError, httpx.TransportError, OutboundHostUnresolved))
        for leaf in leaves
    ):
        return ServiceUnavailableError(
            f"{name} could not be reached. Please try again."
        )
    return ServiceAdapterError(f"Switch could not read {name}'s tools.")


class OAuthAdapter:
    can_issue = True
    read_only = False

    def __init__(
        self,
        definition: ConnectionDefinition,
        client: ClientSource,
        http: httpx.AsyncClient,
    ) -> None:
        oauth = definition.auth.oauth
        identity = definition.auth.identity
        if (
            definition.adapter != "oauth"
            or oauth is None
            or identity is None
            or (definition.mcp is None and definition.cli is None)
        ):
            raise ValueError(f"{definition.slug} is not a complete oauth entry.")
        self._definition = definition
        self._oauth = oauth
        self._identity = identity
        self._mcp_url = (
            None if definition.mcp is None else definition.mcp.servers[0].url
        )
        self._client = client
        self._http = http
        self._pinned = (
            dict(client.client.pinned_choices)
            if isinstance(client, StaticClient)
            else {}
        )
        # By choice key: each choice may be another authorization server.
        self._endpoints: dict[str, AuthorizationEndpoints] = {}

    @property
    def _name(self) -> str:
        return self._definition.name

    # ── The vendor's HTTP side ───────────────────────────────────────────────

    async def _send(self, request: httpx.Request) -> httpx.Response:
        try:
            response = await self._http.send(request, follow_redirects=False)
        except httpx.HTTPError:
            raise ServiceUnavailableError(
                f"{self._name} could not be reached. Please try again."
            ) from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ServiceUnavailableError(
                f"{self._name} is unavailable (HTTP {response.status_code}). "
                "Please try again."
            )
        return response

    def _parsed(self, response: httpx.Response, what: str, limit: int) -> Any:
        if len(response.content) > limit:
            raise ServiceAdapterError(f"{self._name}'s {what} is too large.")
        try:
            return response.json()
        except ValueError:
            return None

    def _json(self, response: httpx.Response, what: str, limit: int) -> dict[str, Any]:
        body = self._parsed(response, what, limit)
        if not isinstance(body, dict):
            raise ServiceAdapterError(f"{self._name}'s {what} is not a JSON object.")
        return body

    async def _metadata(self, candidates: list[str], what: str) -> dict[str, Any]:
        for url in candidates:
            response = await self._send(
                self._http.build_request(
                    "GET", url, headers={"Accept": "application/json"}
                )
            )
            if response.status_code == 200:
                return self._json(response, what, MAX_METADATA_BYTES)
            if response.status_code not in (404, 405):
                raise ServiceAdapterError(
                    f"{self._name}'s {what} could not be read "
                    f"(HTTP {response.status_code})."
                )
        raise ServiceAdapterError(f"{self._name} publishes no {what}.")

    @property
    def pinned_choices(self) -> dict[str, str]:
        """The choices this adapter's app pins; none for most entries."""
        return dict(self._pinned)

    def checked_choices(self, submitted: Mapping[str, str]) -> dict[str, str]:
        """`submitted` as the entry's choices, with the app's pinned ones,
        each checked again against the entry before it is rendered into a
        URL. `ChoicesError` says what does not fit."""
        pins = self._definition.checked_pins(self._pinned)
        return self._oauth.checked_choices(submitted, pins)

    def _checked(self, choices: Mapping[str, str]) -> dict[str, str]:
        """A sign-in's choices, as the entry offers them."""
        try:
            return self.checked_choices(choices)
        except ChoicesError as error:
            raise ServiceAdapterError(str(error)) from None

    def _choices_of(self, secret: ConnectionSecret) -> dict[str, str]:
        """The choices a connection was made with, which its secret keeps;
        none for one made before an entry offered any. One made in another
        account than the app now pins must be made again."""
        stored = secret.values.get("choices", {})
        try:
            return self.checked_choices(stored if isinstance(stored, dict) else {})
        except ChoicesError as error:
            raise ReauthorizationRequiredError(
                f"The {self._name} connector was made for a choice Switch no "
                f"longer offers. {error}"
            ) from None

    async def endpoints(self, choices: Mapping[str, str]) -> AuthorizationEndpoints:
        """The vendor's OAuth endpoints for `choices`: the catalog's, or
        discovered once per choice."""
        checked = self._checked(choices)
        key = choice_key(checked)
        known = self._endpoints.get(key)
        if known is None:
            known = await self._find_endpoints(checked)
            self._endpoints[key] = known
        return known

    async def _find_endpoints(self, choices: dict[str, str]) -> AuthorizationEndpoints:
        if self._oauth.authorization_url is not None and self._oauth.token_url:
            return AuthorizationEndpoints(
                authorization=render(self._oauth.authorization_url, choices),
                token=render(self._oauth.token_url, choices),
                registration=None,
                revocation=None,
                introspection=None,
                resource=None,
                client_authentication="client_secret_post",
            )
        if self._mcp_url is None:
            raise ServiceAdapterError(
                f"{self._name} names no OAuth endpoints and has no MCP server to "
                "discover them from."
            )
        mcp_url = render(self._mcp_url, choices)
        server = urlsplit(mcp_url)
        origin = f"{server.scheme}://{server.netloc}"
        path = server.path.rstrip("/")
        # The server's own answer names its metadata; the well-known addresses
        # are the fallback, and on a host serving several MCP servers the
        # root one may describe another.
        named = await self._resource_metadata_url(mcp_url)
        resource = await self._metadata(
            [named]
            if named is not None
            else [
                *(
                    [f"{origin}/.well-known/oauth-protected-resource{path}"]
                    if path
                    else []
                ),
                f"{origin}/.well-known/oauth-protected-resource",
            ],
            "protected resource metadata",
        )
        # Checked before its authorization servers are trusted: metadata for
        # another server names that server's.
        advertised = _https(resource.get("resource", mcp_url), "resource identifier")
        if not _resource_covers(advertised, mcp_url):
            raise ServiceAdapterError(
                f"{self._name}'s MCP server names another server as its resource."
            )
        servers = resource.get("authorization_servers")
        if not isinstance(servers, list) or not servers:
            raise ServiceAdapterError(
                f"{self._name}'s MCP server names no authorization server."
            )
        issuer = urlsplit(_https(servers[0], "authorization server"))
        issuer_origin = f"{issuer.scheme}://{issuer.netloc}"
        issuer_path = issuer.path.rstrip("/")
        candidates = (
            [
                f"{issuer_origin}/.well-known/oauth-authorization-server{issuer_path}",
                f"{issuer_origin}/.well-known/openid-configuration{issuer_path}",
                f"{issuer_origin}{issuer_path}/.well-known/openid-configuration",
            ]
            if issuer_path
            else [
                f"{issuer_origin}/.well-known/oauth-authorization-server",
                f"{issuer_origin}/.well-known/openid-configuration",
            ]
        )
        metadata = await self._metadata(candidates, "authorization server metadata")
        methods = metadata.get("code_challenge_methods_supported")
        if not isinstance(methods, list) or "S256" not in methods:
            raise ServiceAdapterError(
                f"{self._name}'s authorization server does not offer PKCE with "
                "S256, so Switch cannot sign in to it safely."
            )
        registration = metadata.get("registration_endpoint")
        revocation = metadata.get("revocation_endpoint")
        introspection = metadata.get("introspection_endpoint")
        # The form body, unless the vendor takes a secret only as HTTP Basic:
        # Airtable refuses one in the body. Metadata that lists no methods
        # means Basic (RFC 8414 §2).
        auth_methods = metadata.get(
            "token_endpoint_auth_methods_supported", ["client_secret_basic"]
        )
        basic_only = (
            isinstance(auth_methods, list)
            and "client_secret_basic" in auth_methods
            and "client_secret_post" not in auth_methods
        )
        return AuthorizationEndpoints(
            authorization=_https(
                metadata.get("authorization_endpoint"), "authorization endpoint"
            ),
            token=_https(metadata.get("token_endpoint"), "token endpoint"),
            registration=(
                None
                if registration is None
                else _https(registration, "registration endpoint")
            ),
            revocation=(
                None
                if revocation is None
                else _https(revocation, "revocation endpoint")
            ),
            introspection=(
                None
                if introspection is None
                else _https(introspection, "introspection endpoint")
            ),
            resource=None if self._oauth.omit_resource else advertised,
            client_authentication=(
                "client_secret_basic" if basic_only else "client_secret_post"
            ),
            cimd_supported=metadata.get("client_id_metadata_document_supported")
            is True,
        )

    def _initialize(self, mcp_url: str, headers: Mapping[str, str]) -> httpx.Request:
        """An MCP `initialize` request to `mcp_url`, with `headers`."""
        return self._http.build_request(
            "POST",
            mcp_url,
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
            headers={**headers, "Accept": "application/json, text/event-stream"},
        )

    async def _resource_metadata_url(self, mcp_url: str) -> str | None:
        """Where the MCP server says its metadata is: the `resource_metadata`
        of the 401 it answers a request without a token with (RFC 9728 §5)."""
        response = await self._send(self._initialize(mcp_url, {}))
        if response.status_code != 401:
            return None
        match = re.search(
            r'resource_metadata="([^"]+)"', response.headers.get("www-authenticate", "")
        )
        if match is None:
            return None
        url = _https(match.group(1), "resource metadata")
        if not _same_origin(url, mcp_url):
            raise ServiceAdapterError(
                f"{self._name}'s MCP server names resource metadata on another origin."
            )
        return url

    def current_client_id(self, choices: Mapping[str, str]) -> str | None:
        return self._client.known_client_id(choice_key(choices))

    async def through_registered(
        self, client_id: str, choices: Mapping[str, str]
    ) -> OAuthAdapter | None:
        """An adapter that acts as `client_id`, a client Core registered for
        itself, this one's current or an earlier one (the entry's redirects or
        scopes changed since): the vendor refuses to revoke a sign-in for any
        other client. Core registers its clients public, so the id alone
        identifies an earlier one. None for a client the operator registered."""
        if isinstance(self._client, StaticClient):
            return None
        current = await self._client.credentials(
            await self.endpoints(choices), choice_key(choices)
        )
        if current.client_id == client_id:
            return self
        return OAuthAdapter(
            self._definition,
            StaticClient(
                OAuthClientCredentials(
                    client_id=client_id,
                    client_secret=None,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            self._http,
        )

    async def client_id(self, choices: Mapping[str, str]) -> str:
        """The client a sign-in starting now with `choices` goes through."""
        checked = self._checked(choices)
        return (
            await self._client.credentials(
                await self.endpoints(checked), choice_key(checked)
            )
        ).client_id

    async def _token_request(
        self, form: dict[str, str], choices: Mapping[str, str]
    ) -> TokenAnswer:
        endpoints = await self.endpoints(choices)
        client = await self._client.credentials(endpoints, choice_key(choices))
        identifying, headers = client_fields(endpoints, client)
        data = {**form, **identifying}
        if endpoints.resource is not None:
            data["resource"] = endpoints.resource
        response = await self._send(
            self._http.build_request(
                "POST",
                endpoints.token,
                data=data,
                headers={"Accept": "application/json", **headers},
            )
        )
        if response.status_code == 200:
            body = self._json(response, "token response", MAX_METADATA_BYTES)
            if self._oauth.token_expiry == "introspection":
                body = await self._dated(body, endpoints, client)
            return TokenAnswer(body, client.client_id)
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            error = None
        if error == "invalid_grant":
            raise ReauthorizationRequiredError(
                f"{self._name} refused the sign-in: it was revoked or has lapsed."
            )
        raise ServiceAdapterError(
            f"{self._name} refused Switch's token request "
            f"(HTTP {response.status_code}{f', {error}' if isinstance(error, str) else ''})."
        )

    async def _dated(
        self,
        body: dict[str, Any],
        endpoints: AuthorizationEndpoints,
        client: OAuthClientCredentials,
    ) -> dict[str, Any]:
        """A token answer that names no expiry, with the one the vendor's
        introspection endpoint gives for its access token (RFC 7662 `exp`)."""
        if "expires_in" in body:
            raise ServiceAdapterError(
                f"{self._name}'s token answer says when its access token expires, "
                f"which is not the kind of token Switch takes from {self._name}. "
                "Whoever set up its app must check the app's token settings."
            )
        access_token = body.get("access_token")
        url = self._oauth.introspection_url
        if not isinstance(access_token, str) or not access_token or url is None:
            raise ServiceAdapterError(f"{self._name} returned no access token.")
        identifying, headers = client_fields(endpoints, client)
        response = await self._send(
            self._http.build_request(
                "POST",
                url,
                data={
                    "token": access_token,
                    "token_type_hint": "access_token",
                    **identifying,
                },
                headers={"Accept": "application/json", **headers},
            )
        )
        if response.status_code != 200:
            raise ServiceAdapterError(
                f"{self._name} would not say when its access token expires "
                f"(HTTP {response.status_code})."
            )
        answer = self._json(response, "token introspection", MAX_METADATA_BYTES)
        if answer.get("active") is not True:
            raise ReauthorizationRequiredError(
                f"{self._name} says the token it just issued is not active."
            )
        expires = answer.get("exp")
        if type(expires) is not int:
            raise ServiceAdapterError(
                f"{self._name} did not say when its access token expires."
            )
        return {**body, "expires_in": expires - int(time.time())}

    def _credentials(
        self, body: dict[str, Any], previous: dict[str, Any]
    ) -> dict[str, Any]:
        """The stored secret's values from a token response."""
        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ServiceAdapterError(f"{self._name} returned no access token.")
        token_type = body.get("token_type")
        if isinstance(token_type, str) and token_type.lower() != "bearer":
            raise ServiceAdapterError(
                f"{self._name} returned a {token_type} token, not a bearer token."
            )
        expires_in = body.get("expires_in")
        if type(expires_in) is not int or expires_in <= 0:
            raise ServiceAdapterError(
                f"{self._name} did not say when its access token expires."
            )
        # Without a new one, the refresh token in hand stays good (RFC 6749 §6).
        refresh_token = body.get("refresh_token", previous.get("refresh_token"))
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ServiceAdapterError(
                f"{self._name} returned no refresh token, so Switch could not keep "
                "the connector signed in."
            )
        values = {
            **previous,
            "access_token": access_token,
            "expires_at": time.time() + expires_in,
            "refresh_token": refresh_token,
        }
        scope = body.get("scope")
        if isinstance(scope, str):
            values["scope"] = scope
        if self._oauth.revocation_domain is not None:
            values["instance_url"] = self._instance_origin(
                body.get("instance_url", previous.get("instance_url"))
            )
        return values

    def _instance_origin(self, url: object) -> str:
        """The customer's own origin, held to the catalog's revocation domain:
        Switch sends the refresh token there, so a token response cannot name
        just any host."""
        domain = self._oauth.revocation_domain
        assert domain is not None
        host = urlsplit(_https(url, "instance URL")).hostname or ""
        if not re.fullmatch(rf"[a-z0-9-]+(\.[a-z0-9-]+)*\.{re.escape(domain)}", host):
            raise ServiceAdapterError(
                f"{self._name} named an instance outside {domain}."
            )
        return f"https://{host}"

    # ── Signing in ───────────────────────────────────────────────────────────

    async def authorization_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        scopes: list[str],
        choices: Mapping[str, str],
    ) -> str:
        """Where the person's browser goes to sign in and consent."""
        endpoints = await self.endpoints(choices)
        # Refuse before consent: after it, the sign-in could not name an account.
        if self._identity.introspection and endpoints.introspection is None:
            raise self._no_introspection()
        client = await self._client.credentials(endpoints, choice_key(choices))
        query: dict[str, str] = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        access = self._definition.access
        if access is None or not access.unscoped:
            query["scope"] = " ".join(scopes)
        for key, value in self._oauth.authorization_params.items():
            query[key] = value
        if self._oauth.prompt is not None:
            query["prompt"] = self._oauth.prompt
        if endpoints.resource is not None:
            query["resource"] = endpoints.resource
        separator = "&" if urlsplit(endpoints.authorization).query else "?"
        return f"{endpoints.authorization}{separator}{urlencode(query)}"

    async def exchange_code(
        self,
        *,
        code: str,
        verifier: str,
        redirect_uri: str,
        scopes: list[str],
        choices: Mapping[str, str],
    ) -> SignIn:
        """The sign-in an authorization code stands for; Core keeps it, with
        the choices it was made with."""
        checked = self._checked(choices)
        answer = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
            },
            checked,
        )
        values = self._credentials(answer.body, {"choices": checked})
        granted = values.get("scope")
        return SignIn(
            ConnectionSecret(values),
            granted.split() if isinstance(granted, str) else list(scopes),
            answer.client_id,
            self._naming_fields(answer.body) if self._identity.token_response else {},
        )

    def _naming_fields(self, body: dict[str, Any]) -> dict[str, Any]:
        """Only the values in `body` that the entry's identity reads, at the
        same paths: nothing else a token response holds is kept."""
        ids = self._identity.account_id
        kept: dict[str, Any] = {}
        for path in [*(ids if isinstance(ids, list) else [ids]), self._identity.label]:
            try:
                value = _path_value(body, path)
            except _NotOneEntry:
                continue
            if type(value) not in (str, int):
                continue
            *parents, leaf = path.split(".")
            place: Any = kept
            for part in parents:
                place = place.setdefault(part, {})
                if not isinstance(place, dict):
                    break
            else:
                place[leaf] = value
        return kept

    async def identify_sign_in(
        self, signed_in: SignIn, choices: Mapping[str, str]
    ) -> Identity:
        """The account a sign-in just made acts as: named in its token
        response, for an entry that reads it there, verified via MCP for an
        opaque-identity server, or asked of the vendor."""
        checked = self._checked(choices)
        if self._identity.opaque:
            assert self._mcp_url is not None
            await self._verify_mcp_token(
                signed_in.secret.access_token or "", render(self._mcp_url, checked)
            )
            return self._in_tenant(
                Identity(
                    f"{self._definition.slug}:{secrets.token_urlsafe(16)}",
                    self._identity.label,
                ),
                checked,
            )
        if not self._identity.token_response:
            return await self.identify(signed_in.secret.access_token or "", choices)
        return self._in_tenant(self._identity_of(signed_in.answer), checked)

    async def identify(self, access_token: str, choices: Mapping[str, str]) -> Identity:
        """The account the token acts as, as the catalog says to read it."""
        checked = self._checked(choices)
        if self._identity.token_response or self._identity.opaque:
            raise ServiceAdapterError(
                f"{self._name} names its user only when a sign-in is made, so "
                "Switch cannot ask whose this token is."
            )
        body: dict[str, Any] | list[Any]
        if self._identity.mcp_tool is not None:
            assert self._mcp_url is not None
            body = await self._mcp_identity(
                access_token, render(self._mcp_url, checked)
            )
        elif self._identity.introspection:
            body = await self._introspect(access_token, checked)
        else:
            assert self._identity.url is not None
            response = await self._send(
                self._http.build_request(
                    "GET",
                    render(self._identity.url, checked),
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                    },
                )
            )
            if response.status_code == 401:
                raise ReauthorizationRequiredError(
                    f"{self._name} refused the new sign-in when asked whose it is."
                )
            if response.status_code != 200:
                raise ServiceAdapterError(
                    f"{self._name} would not say whose sign-in this is "
                    f"(HTTP {response.status_code})."
                )
            body = self._account(response)
        return self._in_tenant(self._identity_of(body), checked)

    def _in_tenant(self, identity: Identity, choices: Mapping[str, str]) -> Identity:
        """`identity` within the account the app pins, for an entry whose
        app pins one: a vendor's user ids are its own only inside one
        account, and people see which account an agent acts in."""
        tenant = self._definition.tenant_of(choices)
        if tenant is None:
            return identity
        return Identity(
            f"{tenant}:{identity.account_id}", f"{identity.label} ({tenant})"
        )

    def _identity_from(self, response: httpx.Response) -> Identity:
        """The account the identity call's answer names."""
        return self._identity_of(self._account(response))

    def _account(self, response: httpx.Response) -> dict[str, Any] | list[Any]:
        """The identity call's answer: an object, or a list an identity path
        indexes."""
        body = self._parsed(response, "account", MAX_IDENTITY_BYTES)
        if not isinstance(body, dict | list):
            raise ServiceAdapterError(
                f"{self._name}'s account is not a JSON object or list."
            )
        return body

    def _identity_of(self, body: dict[str, Any] | list[Any]) -> Identity:
        """The account an identity answer's body names."""
        paths = self._identity.account_id
        if paths is None:
            raise ServiceAdapterError(
                f"{self._name} has no account_id path for its identity."
            )
        try:
            parts = (
                [_path_value(body, path) for path in paths]
                if isinstance(paths, list)
                else [_path_value(body, paths)]
            )
            label = _path_value(body, self._identity.label)
        except _NotOneEntry as listed:
            raise ServiceAdapterError(
                f"{self._name} answered with {listed.count} accounts for this "
                "sign-in, and Switch needs exactly one."
            ) from None
        if any(type(part) not in (str, int) or not str(part).strip() for part in parts):
            raise ServiceAdapterError(f"{self._name} did not name the account's id.")
        # Escape each component so a separator in an id cannot alias another account.
        account_id = (
            ":".join(quote(str(part), safe="") for part in parts)
            if isinstance(paths, list)
            else str(parts[0])
        )
        return Identity(
            account_id, label if isinstance(label, str) and label else account_id
        )

    async def _introspect(
        self, access_token: str, choices: dict[str, str]
    ) -> dict[str, Any]:
        """What the authorization server says of the token (RFC 7662), asked
        as the client is at the token endpoint. Only an active token's answer
        names an account."""
        endpoints = await self.endpoints(choices)
        if endpoints.introspection is None:
            raise self._no_introspection()
        client = await self._client.credentials(endpoints, choice_key(choices))
        identifying, headers = client_fields(endpoints, client)
        response = await self._send(
            self._http.build_request(
                "POST",
                endpoints.introspection,
                data={
                    "token": access_token,
                    "token_type_hint": "access_token",
                    **identifying,
                },
                headers={"Accept": "application/json", **headers},
            )
        )
        if response.status_code != 200:
            raise ServiceAdapterError(
                f"{self._name} would not say whose sign-in this is "
                f"(HTTP {response.status_code})."
            )
        body = self._json(response, "token introspection", MAX_METADATA_BYTES)
        if body.get("active") is not True:
            raise ReauthorizationRequiredError(
                f"{self._name} says the new sign-in is not active."
            )
        return body

    def _no_introspection(self) -> ServiceAdapterError:
        return ServiceAdapterError(
            f"{self._name}'s authorization server offers no token "
            "introspection, so Switch cannot tell whose sign-in this is."
        )

    async def _verify_mcp_token(self, access_token: str, mcp_url: str) -> None:
        """Confirm a freshly issued token completes an MCP initialize handshake
        for a vendor that offers no caller-identity endpoint."""
        http = self._http
        if not isinstance(http, GuardedAsyncClient):
            raise ServiceAdapterError(
                f"{self._name} was not checked: Core's HTTP client is not held "
                "to its outbound policy."
            )
        deadline = asyncio.timeout(MCP_IDENTITY_SECONDS)
        budget = _McpBudget(MCP_RESPONSE_BYTES, MCP_IDENTITY_BYTES, deadline)
        failure: ServiceAdapterError | None = None
        diagnostics = MCP_IDENTITY_DIAGNOSTICS.set(True)
        try:
            async with deadline:
                transport = StreamableHttpTransport(
                    mcp_url,
                    headers={"Authorization": f"Bearer {access_token}"},
                    httpx_client_factory=functools.partial(
                        _mcp_http_client,
                        budget=budget,
                        policy=http.policy,
                        verify=http.verify,
                    ),
                )
                async with Client(
                    transport,
                    timeout=MCP_IDENTITY_SECONDS,
                    init_timeout=MCP_IDENTITY_SECONDS,
                    log_handler=_drop_vendor_log,
                ):
                    pass
        except Exception as error:
            failure = self._mcp_failure(error, budget)
        except BaseExceptionGroup as group:
            if not (budget.tripped or deadline.expired()):
                raise
            failure = self._mcp_failure(group, budget)
        finally:
            MCP_IDENTITY_DIAGNOSTICS.reset(diagnostics)
        if failure is not None:
            raise failure

    async def _mcp_identity(self, access_token: str, mcp_url: str) -> dict[str, Any]:
        if self._identity.mcp_tool is None:
            raise ServiceAdapterError(f"{self._name} has no MCP identity source.")
        http = self._http
        if not isinstance(http, GuardedAsyncClient):
            raise ServiceAdapterError(
                f"{self._name} was not asked whose sign-in this is: Core's HTTP "
                "client is not held to its outbound policy."
            )
        deadline = asyncio.timeout(MCP_IDENTITY_SECONDS)
        budget = _McpBudget(MCP_RESPONSE_BYTES, MCP_IDENTITY_BYTES, deadline)
        failure: ServiceAdapterError | None = None
        result: CallToolResult | None = None
        diagnostics = MCP_IDENTITY_DIAGNOSTICS.set(True)
        try:
            async with deadline:
                result = await self._call_identity_tool(
                    http, access_token, mcp_url, budget
                )
        except Exception as error:
            failure = self._mcp_failure(error, budget)
        except BaseExceptionGroup as group:
            # A cancel the SDK's task group wrapped: ours if the deadline
            # passed, otherwise the caller's, which must go on.
            if not (budget.tripped or deadline.expired()):
                raise
            failure = self._mcp_failure(group, budget)
        finally:
            MCP_IDENTITY_DIAGNOSTICS.reset(diagnostics)
        # Raised here, not in the handler, so the error carries no SDK
        # exception: those hold vendor text and the request's bearer token.
        if failure is not None:
            raise failure
        assert result is not None
        if result.isError:
            raise McpIdentityError(self._name, "tool_error")
        if len(result.model_dump_json().encode()) > MCP_RESULT_BYTES:
            raise McpIdentityError(self._name, "bad_result")
        body = _identity_body(result)
        if body is None:
            raise McpIdentityError(self._name, "bad_result")
        return body

    async def _call_identity_tool(
        self,
        http: GuardedAsyncClient,
        access_token: str,
        mcp_url: str,
        budget: _McpBudget,
    ) -> CallToolResult:
        assert self._identity.mcp_tool is not None
        transport = StreamableHttpTransport(
            mcp_url,
            headers={"Authorization": f"Bearer {access_token}"},
            httpx_client_factory=functools.partial(
                _mcp_http_client,
                budget=budget,
                policy=http.policy,
                verify=http.verify,
            ),
        )
        async with Client(
            transport,
            timeout=MCP_IDENTITY_SECONDS,
            init_timeout=MCP_IDENTITY_SECONDS,
            log_handler=_drop_vendor_log,
        ) as client:
            tools = await self._all_tools(client)
            matches = [tool for tool in tools if tool.name == self._identity.mcp_tool]
            if len(matches) != 1:
                raise McpIdentityError(self._name, "tool_not_found")
            tool = matches[0]
            if tool.annotations is None or tool.annotations.readOnlyHint is not True:
                raise McpIdentityError(self._name, "not_read_only")
            arguments = dict(self._identity.arguments or {})
            if not _accepts_arguments(tool.inputSchema, list(arguments)):
                raise McpIdentityError(self._name, "needs_arguments")
            # Sent as a plain request: the SDK's `call_tool` checks the result
            # against the vendor's outputSchema, which can fetch any URL.
            try:
                result: CallToolResult = await client.session.send_request(
                    ClientRequest(
                        CallToolRequest(
                            params=CallToolRequestParams(
                                name=self._identity.mcp_tool, arguments=arguments
                            )
                        )
                    ),
                    CallToolResult,
                )
            except McpError as refused:
                # A tool can refuse its arguments this way, not with an
                # isError result.
                if refused.error.code == INVALID_PARAMS:
                    raise McpIdentityError(self._name, "tool_error") from None
                raise
            return result

    async def _all_tools(self, client: Client) -> list[Tool]:
        return await _all_tools(client, self._name)

    async def tool_annotations(
        self, access_token: str, mcp_url: str
    ) -> dict[str, ToolAnnotation]:
        """Each tool the vendor's MCP server at `mcp_url` lists, with its
        read-only (`readOnlyHint`) and destructive (`destructiveHint`) hints,
        read with the owner's own token. Under the identity call's limits."""
        try:
            tools = await list_mcp_tools(
                self._http,
                self._name,
                mcp_url,
                {"Authorization": f"Bearer {access_token}"},
            )
        except ReauthorizationRequiredError:
            reauth = True
            failed = False
        except ServiceAdapterError:
            reauth = False
            failed = True
        else:
            reauth = False
            failed = False
        if reauth:
            raise ReauthorizationRequiredError(f"{self._name} rejected your sign-in.")
        if failed:
            raise ServiceAdapterError(f"Switch could not read {self._name}'s tools.")
        return {
            tool.name: ToolAnnotation(
                read_only=read_only(tool),
                destructive=tool.annotations is not None
                and tool.annotations.destructiveHint is True,
            )
            for tool in tools
        }

    async def tool_labels(self, access_token: str, mcp_url: str) -> dict[str, bool]:
        """Each tool the vendor's MCP server at `mcp_url` lists, and whether
        the vendor annotates it read-only (`readOnlyHint: true`), read with
        the owner's own token. For showing what each level offers; nothing
        is called. Under the identity call's limits."""
        annotations = await self.tool_annotations(access_token, mcp_url)
        return {name: hint.read_only for name, hint in annotations.items()}

    def _mcp_failure(
        self, error: BaseException, budget: _McpBudget
    ) -> ServiceAdapterError:
        """A new error, of fixed text, for what failed in the identity call."""
        if budget.tripped:
            return McpIdentityError(self._name, "bad_result")
        leaves = list(_leaves(error))
        for leaf in leaves:
            if isinstance(leaf, McpIdentityError):
                return McpIdentityError(self._name, leaf.reason)
        for leaf in leaves:
            # A name that does not resolve is not the policy's refusal: it
            # is unreachable, below.
            if isinstance(leaf, OutboundURLRefused) and not isinstance(
                leaf, OutboundHostUnresolved
            ):
                return ServiceAdapterError(
                    f"{self._name}'s MCP server address is not allowed by this "
                    "server's outbound policy."
                )
        for leaf in leaves:
            if isinstance(leaf, httpx.HTTPStatusError):
                status = leaf.response.status_code
                if status == 401:
                    return ReauthorizationRequiredError(
                        f"{self._name} refused the new sign-in when asked whose it is."
                    )
                if status == 429 or status >= 500:
                    return ServiceUnavailableError(
                        f"{self._name} is unavailable (HTTP {status}). "
                        "Please try again."
                    )
                if 400 <= status < 500:
                    return ServiceAdapterError(
                        f"{self._name} would not say whose sign-in this is "
                        f"(HTTP {status})."
                    )
                # A redirect, which Core does not follow, is not an MCP answer.
                return McpIdentityError(self._name, "protocol_error")
        if budget.deadline.expired() or any(
            isinstance(
                leaf, (TimeoutError, httpx.TransportError, OutboundHostUnresolved)
            )
            or (
                isinstance(leaf, McpError)
                and leaf.error.code in (httpx.codes.REQUEST_TIMEOUT, CONNECTION_CLOSED)
            )
            for leaf in leaves
        ):
            return ServiceUnavailableError(
                f"{self._name} could not be reached. Please try again."
            )
        return McpIdentityError(self._name, "protocol_error")

    # ── A credential pasted in place of a sign-in ────────────────────────────

    def paste_method(self, name: str) -> PasteMethod:
        method = self._definition.auth.paste_method(name)
        if method is None:
            raise ServiceAdapterError(f"{self._name} takes no pasted {name}.")
        return method

    def checked_paste(
        self, method: PasteMethod, submitted: Mapping[str, str]
    ) -> dict[str, str]:
        """The pasted fields, each one printable line, and nothing else."""
        return checked_fields(self._name, method.fields, submitted, {})

    def pasted_secret(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> ConnectionSecret:
        """What a connection made with a pasted credential stores."""
        return ConnectionSecret(
            {
                "access_token": credential_token(values, choices),
                "method": method.name,
                "choices": dict(choices),
            }
        )

    def pasted(self, secret: ConnectionSecret) -> Pasted | None:
        """The pasted credential a connection's secret holds; None for a
        sign-in. One this server no longer takes as it was pasted must be
        pasted again: `ReauthorizationRequiredError`."""
        name = secret.values.get("method")
        if name is None:
            return None
        method = (
            self._definition.auth.paste_method(name) if isinstance(name, str) else None
        )
        if method is None:
            raise ReauthorizationRequiredError(
                f"The {self._name} connector was made with a credential Switch "
                "no longer takes."
            )
        try:
            values = json.loads(secret.access_token or "")["secret"]
        except (ValueError, KeyError, TypeError):
            values = None
        if (
            not isinstance(values, dict)
            or set(values) != method.field_names()
            or not all(isinstance(value, str) for value in values.values())
        ):
            words, _ = credential_words(method.name)
            raise ReauthorizationRequiredError(
                f"The {self._name} connector's pasted {words} no longer fit what "
                "Switch asks for."
            )
        return Pasted(method, values, self._choices_of(secret))

    def _paste_headers(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> dict[str, str]:
        fields = {**values, **choices}
        return {name: render(value, fields) for name, value in method.headers.items()}

    async def _status(self, request: httpx.Request) -> int:
        """The status the vendor answers `request` with, the body unread: an
        MCP server may answer with a stream it keeps open."""
        try:
            response = await self._http.send(
                request, follow_redirects=False, stream=True
            )
        except httpx.HTTPError:
            raise ServiceUnavailableError(
                f"{self._name} could not be reached. Please try again."
            ) from None
        await response.aclose()
        if response.status_code == 429 or response.status_code >= 500:
            raise ServiceUnavailableError(
                f"{self._name} is unavailable (HTTP {response.status_code}). "
                "Please try again."
            )
        return response.status_code

    async def check_pasted(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> PasteExpiry:
        """Whether the vendor's MCP server takes the credential: an MCP
        `initialize` at the entry's first server, at the choices' site, with
        the method's headers. A 401 refuses it for good
        (`ReauthorizationRequiredError`); any other answer but 200 is a
        `ServiceAdapterError`. Who ends it is as the method says."""
        if self._mcp_url is None:
            raise ServiceAdapterError(
                f"{self._name} has no MCP server to check a pasted credential at."
            )
        status = await self._status(
            self._initialize(
                render(self._mcp_url, choices),
                self._paste_headers(method, values, choices),
            )
        )
        if status == 200:
            return method.expires
        words, _ = credential_words(method.name)
        if status == 401:
            raise ReauthorizationRequiredError(
                f"{self._name} refused the pasted {words}, which may be wrong, "
                "revoked or expired."
            )
        raise ServiceAdapterError(
            f"{self._name}'s MCP server would not take the pasted {words} "
            f"(HTTP {status}). Check that the {words} may use it."
        )

    async def identify_pasted(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> Identity:
        """The account a pasted credential acts as, where the entry's
        identity call answers with the method's headers. Where it will not
        (a token not allowed to read the account), the credential's SHA-256
        stands for the account, and the label is the part of it the vendor
        shows (`alias`), or the service and the choices."""
        # The loader refuses paste methods on an entry with no identity url.
        assert self._identity.url is not None
        response = await self._send(
            self._http.build_request(
                "GET",
                render(self._identity.url, choices),
                headers={
                    **self._paste_headers(method, values, choices),
                    "Accept": "application/json",
                },
            )
        )
        if response.status_code == 200:
            return self._in_tenant(self._identity_from(response), choices)
        words, _ = credential_words(method.name)
        return self._in_tenant(
            Identity(
                secret_digest([values[field.name] for field in method.fields]),
                method.alias_of(values)
                or " · ".join([f"{self._name} {words}", *choices.values()]),
            ),
            choices,
        )

    # ── ServiceAdapter ───────────────────────────────────────────────────────

    async def refresh(self, secret: ConnectionSecret) -> ConnectionSecret:
        if secret.values.get("method") is not None:
            # The broker checks a pasted credential instead, and never asks.
            raise ServiceAdapterError(
                f"A credential pasted for {self._name} is not refreshed."
            )
        refresh_token = secret.values.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ReauthorizationRequiredError(
                f"The {self._name} connector holds no refresh token."
            )
        answer = await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
            self._choices_of(secret),
        )
        return ConnectionSecret(self._credentials(answer.body, secret.values))

    async def check_grant(
        self, access_token: str, request: IssueRequest
    ) -> dict[str, Any]:
        if request.resources:
            raise ServiceAdapterError(
                f"A {self._name} grant reaches the whole connector; it names "
                "no resources."
            )
        return {}

    async def issue(self, access: AccessToken, request: IssueRequest) -> IssuedToken:
        await self.check_grant(access.token, request)
        return IssuedToken(
            token=access.token,
            expires_at=access.expires_at,
            resources={},
            revocable=False,
            reach=request.reach,
            withheld=[],
        )

    async def revoke_issued(self, token: str) -> None:
        raise ServiceAdapterError(
            f"A {self._name} token is the owner's own and cannot be revoked alone."
        )

    async def revoke_connection(self, secret: ConnectionSecret, method: str) -> bool:
        if method != "oauth":
            words, pronoun = credential_words(method)
            raise ConnectionNotRevocable(
                f"Switch has forgotten the pasted {self._name} {words} but cannot "
                f"revoke {pronoun}. Revoke {pronoun} in {self._name} to stop "
                f"{pronoun} working."
            )
        if self._oauth.revocation_url is None and not self._oauth.revocation_discovered:
            if self._oauth.remove_access is None:
                raise ServiceAdapterError(
                    f"The {self._name} entry says neither how to revoke a "
                    "sign-in nor where people remove it."
                )
            raise ConnectionNotRevocable(self._oauth.remove_access)
        choices = self._choices_of(secret)
        endpoints = await self.endpoints(choices)
        url = (
            endpoints.revocation
            if self._oauth.revocation_discovered
            else None
            if self._oauth.revocation_url is None
            else render(self._oauth.revocation_url, choices)
        )
        if url is None:
            raise ServiceAdapterError(
                f"{self._name} gives Switch no way to revoke a sign-in."
            )
        if self._oauth.revocation_domain is not None:
            url = (
                self._instance_origin(secret.values.get("instance_url"))
                + urlsplit(url).path
            )
        refresh_token = secret.values.get("refresh_token")
        token, hint = (
            (refresh_token, "refresh_token")
            if isinstance(refresh_token, str) and refresh_token
            else (secret.access_token, "access_token")
        )
        if token is None:
            return False
        client = await self._client.credentials(endpoints, choice_key(choices))
        identifying, headers = client_fields(endpoints, client)
        response = await self._send(
            self._http.build_request(
                "POST",
                url,
                data={"token": token, "token_type_hint": hint, **identifying},
                headers=headers,
            )
        )
        # RFC 7009: a token the server no longer knows is answered 200, but
        # some answer invalid_token. Either way it is gone, but only a 200 may
        # have ended tokens still in use.
        if response.status_code == 200:
            return True
        if response.status_code == 400 and "invalid_token" in response.text:
            return False
        raise ServiceAdapterError(
            f"{self._name} refused to revoke the sign-in (HTTP {response.status_code})."
        )

    def summary(
        self, agent_name: str, access: AccessLevel, resources: dict[str, Any]
    ) -> str:
        verb = "reads and writes" if access == "write" else "reads"
        return f"{agent_name} {verb} {self._name} as you."
