"""Public Switch apps, anonymous visitor sandboxes, Guest Jail, and public CORS.

Allows an externally hosted or Switch-hosted app to serve anonymous visitors
without a Switch Cloud login:
- A workspace admin configures `plugin.public_config` (`PUT /gateway/plugins/{slug}/public`)
  with allowed origins, allowed demo agents, allowed room actions, and sandbox caps.
- Visitors call `POST /gateway/public/apps/{tenant_id}/{slug}/session` to create
  (or resume) a private temporary `PublicSandbox` and receive a signed bearer
  guest token (`scope="public_guest"`).
- `GuestJailMiddleware` enforces a strict route allowlist on every guest request;
  route handlers additionally lock rooms, items, actions, and model overrides
  strictly to the caller's `sandbox_id` and `allowed_agents` / `allowed_actions`.
- `PublicAppsCORSMiddleware` enables browser CORS strictly for origins listed
  in enabled public apps (plus `PLUGIN_APPS_URL`), supporting both `/gateway/*`
  and the kept-store `/plugins/v1/kept/*` routes.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import jwt
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switch_core.chats.views import CamelModel
from switch_core.db.models import Plugin, PublicSandbox, TenantMember, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.gateway.origin_check import (
    check_extra_origin,
    normalise_origin,
)
from switch_core.keys import Keyring, Purpose

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

logger = logging.getLogger(__name__)

PUBLIC_GUEST_SCOPE = "public_guest"
GUEST_SANDBOX_CLAIM = "sandbox_id"
GUEST_PLUGIN_CLAIM = "plugin_slug"
GUEST_TOKEN_QUERY_PARAM = "guest_token"

_CORS_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
_CORS_HEADERS = (
    "Authorization, Content-Type, X-Switch-Client, X-Switch-Workspace, Last-Event-ID"
)
_SSE_TOKEN_QUERY_PATHS = frozenset({"/chats/events", "/chats/activity/events"})
_PUBLIC_ORIGINS_TTL_SECONDS = 30.0
_GUEST_JAIL_REFUSAL = "Guest sessions cannot access this resource."

# Strict route allowlist for `public_guest` tokens on the gateway app (paths are
# relative to `/gateway`). Any route not matched here returns 403 immediately.
_GUEST_ALLOWED_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
    (frozenset({"GET"}), re.compile(r"^/auth/session$")),
    (frozenset({"GET", "POST"}), re.compile(r"^/public(?:/.*)?$")),
    (frozenset({"GET"}), re.compile(r"^/chats$")),
    (frozenset({"GET"}), re.compile(r"^/chats/archived$")),
    (frozenset({"GET"}), re.compile(r"^/chats/events$")),
    (frozenset({"GET"}), re.compile(r"^/chats/activity/events$")),
    (
        frozenset({"GET"}),
        re.compile(
            r"^/chats/[^/]+/(?:messages|activity|members|commands|media(?:/[^/]+)?|items)$"
        ),
    ),
    (
        frozenset({"GET"}),
        re.compile(r"^/chats/[^/]+/threads/[^/]+/messages$"),
    ),
    (
        frozenset({"POST"}),
        re.compile(
            r"^/chats/[^/]+/(?:messages|attachments|controls|warm|archive|unarchive|agents|items)$"
        ),
    ),
    (
        frozenset({"DELETE"}),
        re.compile(r"^/chats/[^/]+/agents/[^/]+$"),
    ),
    (
        frozenset({"POST"}),
        re.compile(r"^/chats/[^/]+/cards/[^/]+/press$"),
    ),
    (
        frozenset({"POST"}),
        re.compile(r"^/chats/[^/]+/items/[^/]+/pass$"),
    ),
    (
        frozenset({"PUT"}),
        re.compile(r"^/chats/[^/]+/read$"),
    ),
    (frozenset({"GET"}), re.compile(r"^/rooms/[^/]+$")),
    (
        frozenset({"PUT"}),
        re.compile(r"^/rooms/[^/]+/agents/[^/]+/settings$"),
    ),
    (frozenset({"GET"}), re.compile(r"^/agents$")),
    (frozenset({"GET"}), re.compile(r"^/plugins/[^/]+$")),
    (frozenset({"POST"}), re.compile(r"^/plugins/[^/]+/actions/[^/]+$")),
)


class PublicAppConfig(CamelModel):
    """Admin-configured public guest access settings for one plug-in."""

    enabled: bool = False
    allowed_origins: list[str] = Field(default_factory=list)
    allowed_agents: list[str] = Field(default_factory=list)
    allowed_actions: list[str] = Field(default_factory=list)
    max_rooms_per_sandbox: int = Field(default=6, ge=1, le=50)
    max_guests_per_sandbox: int = Field(default=5, ge=1, le=50)
    ttl_hours: int = Field(default=24, ge=1, le=168)

    @field_validator("allowed_origins")
    @classmethod
    def _validate_origins(cls, values: list[str]) -> list[str]:
        normalised: list[str] = []
        seen: set[str] = set()
        for raw in values:
            entry = raw.strip()
            if not entry:
                continue
            origin = check_extra_origin(entry)
            if origin not in seen:
                seen.add(origin)
                normalised.append(origin)
        return normalised

    @field_validator("allowed_agents", "allowed_actions")
    @classmethod
    def _validate_names(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            item = raw.strip()
            if item and item not in seen:
                seen.add(item)
                cleaned.append(item)
        return cleaned


def parse_public_config(raw: dict[str, Any] | None) -> PublicAppConfig:
    if not raw or not isinstance(raw, dict):
        return PublicAppConfig()
    try:
        return PublicAppConfig.model_validate(raw)
    except Exception:
        logger.warning("Invalid plugin public_config encountered; treating as disabled")
        return PublicAppConfig()


def dump_public_config(config: PublicAppConfig) -> dict[str, Any]:
    return config.model_dump(mode="json")


class PublicAppConfigResponse(CamelModel):
    tenant_id: str
    slug: str
    name: str
    enabled: bool
    allowed_origins: list[str]
    allowed_agents: list[str]
    allowed_actions: list[str]
    max_rooms_per_sandbox: int
    max_guests_per_sandbox: int
    ttl_hours: int


class PublicAppDiscoveryResponse(CamelModel):
    enabled: bool
    tenant_id: str
    slug: str
    name: str
    allowed_agents: list[str]
    allowed_actions: list[str]
    max_rooms_per_sandbox: int
    ttl_hours: int


class PublicSandboxView(CamelModel):
    id: str
    tenant_id: str
    plugin_slug: str
    max_rooms: int
    max_guests: int
    expires_at: str


class PublicGuestUserView(CamelModel):
    id: str
    name: str
    is_guest: bool = True
    sandbox_id: str


class PublicSessionRequest(BaseModel):
    display_name: str | None = Field(default=None, alias="displayName")

    model_config = {"populate_by_name": True}


class PublicSessionResponse(CamelModel):
    token: str
    expires_at: str
    sandbox: PublicSandboxView
    user: PublicGuestUserView


def extract_guest_bearer(connection: HTTPConnection) -> str | None:
    """Return a bearer token from `Authorization: Bearer <token>`, or for SSE
    stream endpoints an optional `?guest_token=` fallback."""
    auth = connection.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    path = _gateway_relative_path(connection.scope)
    if path in _SSE_TOKEN_QUERY_PATHS:
        query_token = connection.query_params.get(GUEST_TOKEN_QUERY_PARAM)
        if query_token and query_token.strip():
            return query_token.strip()
    return None


def decode_guest_token(token: str, keyring: Keyring) -> dict[str, Any] | None:
    """Decode a signed JWT if and only if it is a valid, unexpired `public_guest` token."""
    for key in keyring.verification_keys(Purpose.SESSION):
        try:
            payload = jwt.decode(token, key, algorithms=["HS256"])
        except jwt.InvalidTokenError:
            continue
        if (
            isinstance(payload, dict)
            and payload.get("scope") == PUBLIC_GUEST_SCOPE
            and isinstance(payload.get("sub"), str)
            and isinstance(payload.get("tenant_id"), str)
            and isinstance(payload.get(GUEST_SANDBOX_CLAIM), str)
            and isinstance(payload.get(GUEST_PLUGIN_CLAIM), str)
        ):
            return payload
        return None
    return None


def mint_guest_token(
    *,
    keyring: Keyring,
    user_id: str,
    tenant_id: str,
    sandbox_id: str,
    plugin_slug: str,
    expires_at: datetime.datetime,
) -> str:
    """Mint a signed bearer JWT for an anonymous guest sandbox session."""
    now = datetime.datetime.now(datetime.UTC)
    payload: dict[str, Any] = {
        "sub": user_id,
        "scope": PUBLIC_GUEST_SCOPE,
        "tenant_id": tenant_id,
        GUEST_SANDBOX_CLAIM: sandbox_id,
        GUEST_PLUGIN_CLAIM: plugin_slug,
        "sv": 0,
        "sid": str(uuid.uuid4()),
        "auth_time": int(now.timestamp()),
        "iat": now,
        "exp": expires_at,
    }
    return jwt.encode(
        payload,
        keyring.derive(Purpose.SESSION),
        algorithm="HS256",
        headers={"kid": keyring.current.id},
    )


def _gateway_relative_path(scope: Scope) -> str:
    path = str(scope.get("path") or "")
    root = str(scope.get("root_path") or "")
    if root and path.startswith(root):
        path = path[len(root) :]
    if path.startswith("/gateway/"):
        path = path[len("/gateway") :]
    elif path == "/gateway":
        path = "/"
    return path.rstrip("/") or "/"


def guest_route_allowed(method: str, path: str) -> bool:
    upper = method.upper()
    if upper == "OPTIONS":
        return True
    normalised = path.rstrip("/") or "/"
    for methods, pattern in _GUEST_ALLOWED_ROUTES:
        if upper in methods and pattern.fullmatch(normalised) is not None:
            return True
    return False


class GuestJailMiddleware:
    """Hard route-level allowlist for `public_guest` tokens on `gateway_app`.

    Runs before any route handler. If a request authenticates with a verified
    `public_guest` bearer token (or cookie carrying `scope="public_guest"`),
    only explicitly allowed sandbox routes may proceed; everything else is
    refused with 403.
    """

    def __init__(self, app: ASGIApp, *, keyring: Keyring) -> None:
        self.app = app
        self._keyring = keyring

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        token = extract_guest_bearer(conn)
        if token is None:
            cookie_token = conn.cookies.get("switch_auth")
            if cookie_token:
                token = cookie_token
        if token is not None:
            claims = decode_guest_token(token, self._keyring)
            if claims is not None:
                path = _gateway_relative_path(scope)
                if not guest_route_allowed(scope.get("method", "GET"), path):
                    body = json.dumps({"detail": _GUEST_JAIL_REFUSAL}).encode("utf-8")
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 403,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode("ascii")),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


class PublicAppOrigins:
    """TTL-cached union of all `allowed_origins` across enabled public plug-ins."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        apps_url: str | None = None,
        ttl_seconds: float = _PUBLIC_ORIGINS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._apps_origin = normalise_origin(apps_url) if apps_url else None
        self._ttl = ttl_seconds
        self._clock = clock
        self._origins: frozenset[str] | None = None
        self._read_at = 0.0
        self._lock = asyncio.Lock()

    def forget(self) -> None:
        self._read_at = float("-inf")

    async def origins(self) -> frozenset[str]:
        if self._origins is not None and self._clock() - self._read_at < self._ttl:
            return self._origins
        async with self._lock:
            if self._origins is not None and self._clock() - self._read_at < self._ttl:
                return self._origins
            try:
                self._origins = await self._read()
            except Exception:
                if self._origins is None:
                    logger.warning(
                        "Failed to read public app origins; falling back to apps_url only",
                        exc_info=True,
                    )
                    self._origins = (
                        frozenset({self._apps_origin})
                        if self._apps_origin
                        else frozenset()
                    )
                else:
                    logger.warning(
                        "Failed to refresh public app origins; keeping cached set",
                        exc_info=True,
                    )
            self._read_at = self._clock()
            return self._origins

    async def _read(self) -> frozenset[str]:
        found: set[str] = set()
        if self._apps_origin:
            found.add(self._apps_origin)
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                rows = await session.scalars(
                    select(Plugin.public_config).where(
                        Plugin.public_config.is_not(None)
                    )
                )
                for raw in rows:
                    cfg = parse_public_config(raw)
                    if cfg.enabled:
                        found.update(cfg.allowed_origins)
        return frozenset(found)


class PublicAppsCORSMiddleware:
    """ASGI CORS middleware allowing cross-origin browser requests strictly from
    origins registered on enabled public Switch apps."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        origins: Callable[[], Awaitable[frozenset[str]]],
        path_prefixes: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self._origins = origins
        self._path_prefixes = path_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if self._path_prefixes is not None and not any(
            path.startswith(p) for p in self._path_prefixes
        ):
            await self.app(scope, receive, send)
            return

        raw_origin = None
        for name, value in scope.get("headers") or []:
            if name.lower() == b"origin":
                raw_origin = value.decode("latin-1")
                break

        normalised = normalise_origin(raw_origin) if raw_origin else None
        if normalised is None:
            await self.app(scope, receive, send)
            return

        allowed = await self._origins()
        if normalised not in allowed:
            await self.app(scope, receive, send)
            return

        origin_bytes = normalised.encode("latin-1")
        if scope.get("method", "").upper() == "OPTIONS":
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": [
                        (b"access-control-allow-origin", origin_bytes),
                        (
                            b"access-control-allow-methods",
                            _CORS_METHODS.encode("ascii"),
                        ),
                        (
                            b"access-control-allow-headers",
                            _CORS_HEADERS.encode("ascii"),
                        ),
                        (b"access-control-max-age", b"600"),
                        (b"vary", b"Origin"),
                        (b"content-length", b"0"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                existing_names = {k.lower() for k, _ in headers}
                if b"access-control-allow-origin" not in existing_names:
                    headers.append((b"access-control-allow-origin", origin_bytes))
                if b"access-control-expose-headers" not in existing_names:
                    headers.append((b"access-control-expose-headers", b"Link, ETag"))
                # Merge Vary: Origin
                has_vary_origin = any(
                    k.lower() == b"vary" and b"origin" in v.lower() for k, v in headers
                )
                if not has_vary_origin:
                    headers.append((b"vary", b"Origin"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cors)


def _sanitise_display_name(raw: str | None) -> str:
    if not raw or not raw.strip():
        return "Visitor"
    cleaned = " ".join(raw.strip().split())
    return cleaned[:48] if cleaned else "Visitor"


def create_public_apps_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
) -> APIRouter:
    """Public anonymous discovery & guest sandbox bootstrap routes under `/public`."""
    router = APIRouter(prefix="/public", tags=["public-apps"])

    @router.get(
        "/apps/{tenant_id}/{slug}/config",
        response_model=PublicAppDiscoveryResponse,
    )
    async def get_public_app_config(
        tenant_id: str,
        slug: str,
    ) -> PublicAppDiscoveryResponse:
        async with tenant_session(session_factory, tenant_id) as session:
            plugin = await session.scalar(select(Plugin).where(Plugin.slug == slug))
            if plugin is None:
                raise HTTPException(status_code=404, detail="Public app not found.")
            pub = parse_public_config(plugin.public_config)
            if not pub.enabled:
                raise HTTPException(status_code=404, detail="Public app not found.")
            return PublicAppDiscoveryResponse(
                enabled=True,
                tenant_id=tenant_id,
                slug=plugin.slug,
                name=plugin.name,
                allowed_agents=pub.allowed_agents,
                allowed_actions=pub.allowed_actions,
                max_rooms_per_sandbox=pub.max_rooms_per_sandbox,
                ttl_hours=pub.ttl_hours,
            )

    @router.post(
        "/apps/{tenant_id}/{slug}/session",
        response_model=PublicSessionResponse,
    )
    async def create_or_resume_public_session(
        tenant_id: str,
        slug: str,
        request: Request,
        body: PublicSessionRequest | None = None,
    ) -> PublicSessionResponse:
        now = datetime.datetime.now(datetime.UTC)
        # Check if caller already holds a valid guest token for this (tenant, slug)
        existing_token = extract_guest_bearer(request)
        existing_claims = (
            decode_guest_token(existing_token, config.keyring)
            if existing_token
            else None
        )

        async with tenant_session(session_factory, tenant_id) as session:
            plugin = await session.scalar(select(Plugin).where(Plugin.slug == slug))
            if plugin is None:
                raise HTTPException(status_code=404, detail="Public app not found.")
            pub = parse_public_config(plugin.public_config)
            if not pub.enabled:
                raise HTTPException(status_code=404, detail="Public app not found.")

            # Idempotent resume when the caller presents an active token for this app
            if (
                existing_claims is not None
                and existing_claims.get("tenant_id") == tenant_id
                and existing_claims.get(GUEST_PLUGIN_CLAIM) == slug
            ):
                sb_id = str(existing_claims[GUEST_SANDBOX_CLAIM])
                uid = str(existing_claims["sub"])
                sandbox = await session.get(PublicSandbox, (tenant_id, sb_id))
                guest_user = await session.get(User, uid)
                if (
                    sandbox is not None
                    and sandbox.revoked_at is None
                    and sandbox.expires_at > now
                    and guest_user is not None
                    and guest_user.sandbox_id == sandbox.id
                ):
                    sandbox.last_active_at = now
                    await session.commit()
                    refreshed = mint_guest_token(
                        keyring=config.keyring,
                        user_id=guest_user.id,
                        tenant_id=tenant_id,
                        sandbox_id=sandbox.id,
                        plugin_slug=slug,
                        expires_at=sandbox.expires_at,
                    )
                    return PublicSessionResponse(
                        token=refreshed,
                        expires_at=sandbox.expires_at.isoformat(),
                        sandbox=PublicSandboxView(
                            id=sandbox.id,
                            tenant_id=tenant_id,
                            plugin_slug=slug,
                            max_rooms=sandbox.max_rooms,
                            max_guests=sandbox.max_guests,
                            expires_at=sandbox.expires_at.isoformat(),
                        ),
                        user=PublicGuestUserView(
                            id=guest_user.id,
                            name=guest_user.name,
                            sandbox_id=sandbox.id,
                        ),
                    )

            # Rate-limit fresh sandbox creation per client IP (resuming an
            # active token above is never charged).
            from switch_core.gateway.login_limits import admit_public_guest_session

            await admit_public_guest_session(session, request)

            # Create a fresh sandbox + ephemeral guest user + tenant membership
            sandbox_id = str(uuid.uuid4())
            user_id = str(uuid.uuid4())
            display_name = _sanitise_display_name(
                body.display_name if body is not None else None
            )
            expires_at = now + datetime.timedelta(hours=pub.ttl_hours)

            guest_user = User(
                id=user_id,
                name=display_name,
                email=f"guest-{user_id.replace('-', '')[:16]}@guest.switch.local",
                role="member",
                password_hash=None,
                sandbox_id=sandbox_id,
            )
            session.add(guest_user)
            await session.flush()

            session.add(
                TenantMember(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    role="member",
                )
            )
            sandbox = PublicSandbox(
                id=sandbox_id,
                tenant_id=tenant_id,
                plugin_slug=slug,
                created_by_user_id=user_id,
                max_rooms=pub.max_rooms_per_sandbox,
                max_guests=pub.max_guests_per_sandbox,
                last_active_at=now,
                expires_at=expires_at,
            )
            session.add(sandbox)
            await session.commit()

            token = mint_guest_token(
                keyring=config.keyring,
                user_id=guest_user.id,
                tenant_id=tenant_id,
                sandbox_id=sandbox.id,
                plugin_slug=slug,
                expires_at=expires_at,
            )
            return PublicSessionResponse(
                token=token,
                expires_at=expires_at.isoformat(),
                sandbox=PublicSandboxView(
                    id=sandbox.id,
                    tenant_id=tenant_id,
                    plugin_slug=slug,
                    max_rooms=sandbox.max_rooms,
                    max_guests=sandbox.max_guests,
                    expires_at=expires_at.isoformat(),
                ),
                user=PublicGuestUserView(
                    id=guest_user.id,
                    name=guest_user.name,
                    sandbox_id=sandbox.id,
                ),
            )

    @router.get("/sandboxes/current", response_model=PublicSandboxView)
    async def get_current_sandbox(request: Request) -> PublicSandboxView:
        token = extract_guest_bearer(request)
        claims = decode_guest_token(token, config.keyring) if token else None
        if claims is None:
            raise HTTPException(status_code=401, detail="Guest session required.")
        tenant_id = str(claims["tenant_id"])
        sandbox_id = str(claims[GUEST_SANDBOX_CLAIM])
        now = datetime.datetime.now(datetime.UTC)
        async with tenant_session(session_factory, tenant_id) as session:
            sandbox = await session.get(PublicSandbox, (tenant_id, sandbox_id))
            if (
                sandbox is None
                or sandbox.revoked_at is not None
                or sandbox.expires_at <= now
            ):
                raise HTTPException(status_code=401, detail="Sandbox expired.")
            return PublicSandboxView(
                id=sandbox.id,
                tenant_id=tenant_id,
                plugin_slug=sandbox.plugin_slug,
                max_rooms=sandbox.max_rooms,
                max_guests=sandbox.max_guests,
                expires_at=sandbox.expires_at.isoformat(),
            )

    return router
