"""Every URL an installed app's screens are served at, in any workspace,
held in process.

The Origin check (`gateway/origin_check.py`), the single sign-on landing
(`gateway/oidc_routes._landing`) and `GET /auth/config` run before anyone
knows which workspace a request is for, so they read the union over every
workspace. That union is read once per workspace (`all_tenant_ids`, then a
scoped read in each, as every cross-workspace pass does) and kept here. A
app written through this process forgets it at once (`forget`); one written
through another replica is seen here once the union is older than
`TTL_SECONDS`, when the next question reads it again. With apps off
(the `apps` feature flag) there are none.

A server with an apps address (`apps_address.py`) serves every hosted
app's screens under one path of it, and that path is among the URLs
whatever is installed: a first version, looked at before its app is
installed, calls the gateway from there like any other.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from switch_core.apps.apps_address import HOSTED_PREFIX
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_store import AppStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.gateway.origin_check import normalise_origin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

# How stale the union may be on one replica after a app is installed,
# changed or removed through another.
TTL_SECONDS = 30.0


class InstalledAppUrls:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        enabled: bool,
        apps_url: str | None,
        ttl_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self._session_factory = session_factory
        self._enabled = enabled
        self._hosted = (f"{apps_url}{HOSTED_PREFIX}",) if apps_url is not None else ()
        self._ttl = ttl_seconds
        self._clock = clock
        self._store = AppStore()
        self._urls: tuple[str, ...] | None = None
        self._read_at = 0.0
        self._lock = asyncio.Lock()

    def forget(self) -> None:
        """Read the union again at the next question: a app was written."""
        self._read_at = float("-inf")

    def trusted_urls(self) -> tuple[str, ...]:
        """Server-owned hosted app URL prefixes only (never tenant-writable
        `App.urls`), safe for Origin checks, OIDC redirects, and unauthenticated
        `/auth/config` without cross-tenant DB fan-out."""
        if not getattr(self, "_enabled", False):
            return ()
        return self._hosted

    async def trusted_origins(self) -> frozenset[str]:
        """Origins of server-owned hosted app URLs only, for Origin checks."""
        return frozenset(
            origin
            for url in self.trusted_urls()
            if (origin := normalise_origin(url)) is not None
        )

    async def urls(self) -> tuple[str, ...]:
        """Every URL an installed app is served at, sorted and once each."""
        if not self._enabled:
            return ()
        if self._urls is not None and self._clock() - self._read_at < self._ttl:
            return self._urls
        async with self._lock:
            if self._urls is not None and self._clock() - self._read_at < self._ttl:
                return self._urls
            try:
                self._urls = await self._read()
            except Exception:
                if self._urls is None:
                    raise
                logger.error(
                    "Could not read the installed apps' URLs again; the Origin "
                    "check and sign-in keep the ones read %.0f s ago",
                    self._clock() - self._read_at,
                    exc_info=True,
                )
            self._read_at = self._clock()
            return self._urls

    async def origins(self) -> frozenset[str]:
        """Each installed app URL's origin, for the Origin check."""
        return frozenset(
            origin
            for url in await self.urls()
            if (origin := normalise_origin(url)) is not None
        )

    async def _read(self) -> tuple[str, ...]:
        found: set[str] = set()
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                found.update(await self._store.urls(session))
        return tuple(sorted(found.union(self._hosted)))


def installed_app_urls(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    enabled: bool,
    apps_url: str | None,
) -> InstalledAppUrls:
    """`apps_url` is the apps address, None for a server with none."""
    return InstalledAppUrls(
        session_factory,
        enabled=enabled,
        apps_url=apps_url,
        ttl_seconds=TTL_SECONDS,
        clock=time.monotonic,
    )
