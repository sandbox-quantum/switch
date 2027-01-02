"""The OAuth client Core registers for itself at a vendor that offers no other.

Dynamic client registration (RFC 7591): on the first connect to such a
service, Core registers once for the whole deployment and keeps the vendor's
answer in `service_oauth_clients`, encrypted with the keyring. Every
workspace's sign-ins to the service then go through that one client. A
service whose entry asks for a choice before signing in (a vendor's site)
registers once per choice, since each may be another authorization server:
one client per site, none replacing another. The table is deployment-wide
and carries no tenant, so it is read in a session bound to none.

Where a sign-in may return is fixed at registration: Switch Console's
listener on 127.0.0.1 (any port, as RFC 8252 lets a native client ask), and
Core's own callback only where sign-ins come back through it, because the
entry lists no other way or the server names it (`SERVICE_SIGN_IN_REDIRECT`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters import (
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.oauth import (
    AuthorizationEndpoints,
    OAuthClientCredentials,
)
from switch_core.connections.loader import Connection, RedirectMode
from switch_core.db.models import ServiceOAuthClient
from switch_core.keys import Keyring

logger = logging.getLogger(__name__)

# Where Switch Console's listener takes a sign-in's code back.
LOOPBACK_CALLBACK_PATH = "/switch-services/callback"
LOOPBACK_REDIRECT_URI = f"http://127.0.0.1{LOOPBACK_CALLBACK_PATH}"


def core_callback(public_url: str, service: str) -> str:
    """Core's own callback for `service`'s sign-ins."""
    return (
        f"{public_url.rstrip('/')}/gateway/service-connections/{service}/flows/callback"
    )


def is_https_url(url: str | None) -> bool:
    """Whether `url` is a valid https:// URL with a hostname and no userinfo."""
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
    )


def cimd_client_id(public_url: str, service: str) -> str:
    """Core's HTTPS Client ID Metadata Document URL for `service`."""
    return (
        f"{public_url.rstrip('/')}/gateway/service-connections/"
        f"{service}/client-metadata.json"
    )


def cimd_document(
    *,
    public_url: str,
    server_name: str,
    service: str,
    modes: list[RedirectMode],
    loopback_ports: list[int] | None,
) -> dict[str, Any]:
    """Static Client ID Metadata Document (MCP CIMD) served for `service`.

    Constructed strictly from server configuration (`public_url` and
    `server_name`), never from request headers, carrying no secrets or
    per-tenant state.
    """
    origin = public_url.rstrip("/")
    return {
        "client_id": cimd_client_id(origin, service),
        "client_name": client_name(origin, server_name),
        "client_uri": origin,
        "redirect_uris": redirect_uris(service, modes, origin, loopback_ports),
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


@dataclass(frozen=True)
class CimdClient:
    """A public OAuth client identified by Core's HTTPS Client ID Metadata
    Document URL (MCP CIMD). Uses PKCE S256 with no client secret."""

    service: str
    name: str
    metadata_url: str

    def known_client_id(self, choice: str) -> str | None:
        return self.metadata_url

    async def credentials(
        self, endpoints: AuthorizationEndpoints, choice: str
    ) -> OAuthClientCredentials:
        if not endpoints.cimd_supported:
            raise ServiceAdapterError(
                f"{self.name}'s authorization server does not advertise "
                "Client ID Metadata Document support "
                "(client_id_metadata_document_supported)."
            )
        return OAuthClientCredentials(
            client_id=self.metadata_url,
            client_secret=None,
            authentication=None,
            pinned_choices={},
        )


def loopback_redirect(port: int) -> str:
    return f"http://127.0.0.1:{port}{LOOPBACK_CALLBACK_PATH}"


def preferred_mode(
    modes: list[RedirectMode], named: RedirectMode | None
) -> RedirectMode:
    """The way back a service's sign-ins take on a server that can offer
    every way: the one `SERVICE_SIGN_IN_REDIRECT` names, which the server
    checked its entry lists as it started, else the first the entry lists."""
    return named if named is not None else modes[0]


def sign_in_mode(
    modes: list[RedirectMode], named: RedirectMode | None, public_url: str | None
) -> RedirectMode | None:
    """The way back a service's sign-ins take on this server: the preferred
    one where this server can offer it, else loopback where the entry lists
    it, since Core's callback needs the public URL; None where it can offer
    neither."""
    preferred = preferred_mode(modes, named)
    if preferred == "loopback" or public_url is not None:
        return preferred
    return "loopback" if "loopback" in modes else None


def _listed_modes(entry: Connection) -> list[RedirectMode]:
    oauth = entry.definition.auth.oauth
    return [] if oauth is None else oauth.redirect


def check_sign_in_redirects(
    catalog: dict[str, Connection], named: dict[str, RedirectMode]
) -> None:
    """Refuse a `SERVICE_SIGN_IN_REDIRECT` that names a service not in the
    catalog, or a way back its entry does not list."""
    for slug, mode in named.items():
        entry = catalog.get(slug)
        if entry is None:
            raise ValueError(
                f"SERVICE_SIGN_IN_REDIRECT names {slug!r}, which is not in the catalog."
            )
        allowed = _listed_modes(entry)
        if mode not in allowed:
            raise ValueError(
                f"SERVICE_SIGN_IN_REDIRECT names {mode!r} for {slug}, which "
                + (
                    "allows only " + " or ".join(repr(listed) for listed in allowed)
                    if allowed
                    else "allows none: it has no OAuth sign-in"
                )
                + "."
            )


def sign_in_redirect_warnings(
    catalog: dict[str, Connection],
    named: dict[str, RedirectMode],
    public_url: str | None,
) -> list[str]:
    """A warning for each service `SERVICE_SIGN_IN_REDIRECT` sends back
    through Core whose sign-ins cannot come back that way on this server."""
    warnings = []
    for slug, mode in named.items():
        if mode != "core":
            continue
        actual = sign_in_mode(_listed_modes(catalog[slug]), mode, public_url)
        if actual == "core":
            continue
        warnings.append(
            f"SERVICE_SIGN_IN_REDIRECT names 'core' for {slug}, but "
            "GATEWAY_PUBLIC_URL is unset, so "
            + (
                f"{slug}'s sign-ins come back to Switch Console (loopback) instead."
                if actual == "loopback"
                else f"{slug} cannot be connected until it is set."
            )
        )
    return warnings


def redirect_uris(
    service: str,
    modes: list[RedirectMode],
    public_url: str | None,
    loopback_ports: list[int] | None,
) -> list[str]:
    """Every redirect a client lists for `service` on this server: Switch
    Console's listener where the entry lists loopback, one per loopback port
    where the vendor matches the port too, or one with no port, which RFC 8252
    lets a native client use on any; and Core's callback where the entry lists
    core and the server has a public URL, whichever way Console's sign-ins
    come back, since sign-ins started on the web always come back there."""
    uris = []
    if "loopback" in modes:
        if loopback_ports is None:
            uris.append(LOOPBACK_REDIRECT_URI)
        else:
            uris.extend(loopback_redirect(port) for port in loopback_ports)
    if public_url is not None and "core" in modes:
        uris.append(core_callback(public_url, service))
    return uris


def client_name(
    public_url: str | None, server_name: str, *, plain: bool = False
) -> str:
    """What the vendor's consent screen calls Switch: it and its host."""
    host = urlsplit(public_url).hostname if public_url else None
    target = host or server_name
    if plain:
        cleaned = re.sub(r"[^A-Za-z0-9 -]+", "-", target).strip(" -")
        return f"Switch - {cleaned}" if cleaned else "Switch"
    return f"Switch ({target})"


class RegisteredClient:
    """The client Core registered at `service`'s vendor for each choice,
    registering each once.

    Registration takes a lock held in the database, so two connects at once,
    on any replica, register one client. A vendor that moves its registration
    endpoint, or a catalog that changes the redirects or scopes registered,
    gets a new registration rather than a client that no longer fits.

    The client asks for no secret: PKCE protects its sign-ins. A vendor that
    issues one anyway, for a client registered without one, has it ignored;
    one that registers the client to authenticate with it is answered so.
    """

    def __init__(
        self,
        *,
        service: str,
        name: str,
        session_factory: async_sessionmaker[AsyncSession],
        keyring: Keyring,
        http: httpx.AsyncClient,
        client_name: str,
        redirect_uris: list[str],
        scopes: list[str],
    ) -> None:
        if not redirect_uris:
            raise ValueError(f"{service} has no redirect Switch can register.")
        self._service = service
        self._name = name
        self._session_factory = session_factory
        self._keyring = keyring
        self._http = http
        self._client_name = client_name
        # What the registration asks for, kept beside the vendor's answer.
        self._request = {"redirect_uris": redirect_uris, "scope": " ".join(scopes)}
        # By choice: where each was registered, and the client.
        self._known: dict[str, tuple[str, OAuthClientCredentials]] = {}
        self._lock = asyncio.Lock()

    def known_client_id(self, choice: str) -> str | None:
        known = self._known.get(choice)
        return None if known is None else known[1].client_id

    async def credentials(
        self, endpoints: AuthorizationEndpoints, choice: str
    ) -> OAuthClientCredentials:
        endpoint = endpoints.registration
        if endpoint is None:
            raise ServiceAdapterError(
                f"{self._name}'s authorization server offers no client "
                "registration, so Switch has no client to sign in with."
            )
        async with self._lock:
            known = self._known.get(choice)
            if known is not None and known[0] == endpoint:
                return known[1]
            # The empty choice takes the lock a release from before choices
            # took, so the two register one client between them.
            lock = f"service-oauth-client:{self._service}" + (
                f":{choice}" if choice else ""
            )
            async with self._session_factory() as session:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": lock},
                )
                row = await session.get(
                    ServiceOAuthClient, (self._service, choice), populate_existing=True
                )
                stored = (
                    None
                    if row is None
                    else json.loads(self._keyring.decrypt(row.encrypted_secret))
                )
                if (
                    row is not None
                    and row.registration_endpoint == endpoint
                    and isinstance(stored, dict)
                    and stored.get("request") == self._request
                ):
                    client = _credentials(stored["answer"])
                else:
                    answer = await self._register(endpoint)
                    client = _credentials(answer)
                    encrypted = self._keyring.encrypt(
                        json.dumps({"request": self._request, "answer": answer})
                    )
                    if row is None:
                        session.add(
                            ServiceOAuthClient(
                                service=self._service,
                                choice=choice,
                                registration_endpoint=endpoint,
                                oauth_client_id=client.client_id,
                                encrypted_secret=encrypted,
                            )
                        )
                    else:
                        row.registration_endpoint = endpoint
                        row.oauth_client_id = client.client_id
                        row.encrypted_secret = encrypted
                await session.commit()
            self._known[choice] = (endpoint, client)
            return client

    async def _register(self, endpoint: str) -> dict[str, Any]:
        try:
            response = await self._http.post(
                endpoint,
                json={
                    "client_name": self._client_name,
                    # An empty scope is refused by some servers (Clay: invalid_scope).
                    **{key: value for key, value in self._request.items() if value},
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
                headers={"Accept": "application/json"},
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise ServiceUnavailableError(
                f"{self._name} could not be reached to register Switch. Please try again."
            ) from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ServiceUnavailableError(
                f"{self._name} is unavailable (HTTP {response.status_code}). "
                "Please try again."
            )
        if response.status_code not in (200, 201):
            reason = _oauth_error(response)
            raise ServiceAdapterError(
                f"{self._name} refused to register Switch as a client "
                f"(HTTP {response.status_code}{'' if reason is None else f': {reason}'})."
            )
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise ServiceAdapterError(f"{self._name}'s registration is not JSON.")
        _credentials(answer)
        return answer


def _oauth_error(response: httpx.Response) -> str | None:
    """The vendor's registration error (RFC 7591 §3.2.2) in its own words, shortened."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    for key in ("error_description", "error"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:200]
    return None


def _credentials(answer: dict[str, Any]) -> OAuthClientCredentials:
    client_id = answer.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise ServiceAdapterError("The vendor's registration named no client.")
    # Asked for as a public client, but the answer says how the vendor
    # registered it (RFC 7591 §3.2.1), and one naming no method means Basic
    # (§2). Atlassian answers `none` and issues a secret all the same.
    method = answer.get("token_endpoint_auth_method", "client_secret_basic")
    secret = answer.get("client_secret")
    if method == "none" or not isinstance(secret, str) or not secret:
        return OAuthClientCredentials(
            client_id, None, authentication=None, pinned_choices={}
        )
    if method not in ("client_secret_basic", "client_secret_post"):
        # The method is the vendor's text, so only the log names it.
        logger.warning("Unsupported client authentication method: %r", method)
        raise ServiceAdapterError(
            "The vendor registered Switch with a client authentication method "
            "that Switch does not support."
        )
    return OAuthClientCredentials(
        client_id, secret, authentication=method, pinned_choices={}
    )
