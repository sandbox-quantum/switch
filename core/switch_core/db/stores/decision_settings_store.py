"""A workspace's choice of decision backend for auto-route, and its default
routing mode for rooms (`decision_settings`).

No row, or no backend in it, means the workspace uses the server default. Every query names the
workspace it is for, so a caller resolving another room's workspace (the
decision worker) and a request bound to its own read the same way.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import DecisionSettings
from switch_core.decision.routing import RoutingMode, parse_default


class DecisionSettingsStore:
    async def get(
        self, session: AsyncSession, tenant_id: str
    ) -> DecisionSettings | None:
        result = await session.execute(
            select(DecisionSettings)
            .where(DecisionSettings.tenant_id == tenant_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_for_update(
        self, session: AsyncSession, tenant_id: str
    ) -> DecisionSettings | None:
        """The row, locked until the caller's transaction ends: a save reads
        the stored key to keep it, and two saves at once must not each keep a
        key the other replaced."""
        result = await session.execute(
            select(DecisionSettings)
            .where(DecisionSettings.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def save(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        backend: str,
        endpoint: str | None,
        api_key_encrypted: str | None,
        threshold: float | None,
    ) -> DecisionSettings:
        """Write the workspace's row exactly as given, replacing any there."""
        values = {
            "backend": backend,
            "endpoint": endpoint,
            "api_key_encrypted": api_key_encrypted,
            "threshold": threshold,
        }
        await session.execute(
            insert(DecisionSettings)
            .values(tenant_id=tenant_id, **values)
            .on_conflict_do_update(
                index_elements=[DecisionSettings.tenant_id],
                set_={**values, "updated_at": func.now()},
            )
        )
        await session.flush()
        saved = await self.get(session, tenant_id)
        assert saved is not None
        return saved

    async def clear(self, session: AsyncSession, tenant_id: str) -> None:
        """The backend back to the server default. The workspace's default
        routing mode is kept; a row left holding nothing is deleted."""
        await session.execute(
            update(DecisionSettings)
            .where(DecisionSettings.tenant_id == tenant_id)
            .values(backend=None, endpoint=None, api_key_encrypted=None, threshold=None)
        )
        await self._delete_if_empty(session, tenant_id)

    async def default_routing(
        self, session: AsyncSession, tenant_id: str
    ) -> RoutingMode | None:
        """The routing mode the workspace's rooms follow until they choose
        their own; None follows the server's."""
        value = await session.scalar(
            select(DecisionSettings.default_routing).where(
                DecisionSettings.tenant_id == tenant_id
            )
        )
        return parse_default(value)

    async def set_default_routing(
        self, session: AsyncSession, tenant_id: str, mode: RoutingMode | None
    ) -> None:
        """Set the workspace's default routing mode, or with None follow the
        server's. The backend choice is left as it is."""
        value = None if mode is None else mode.value
        await session.execute(
            insert(DecisionSettings)
            .values(tenant_id=tenant_id, backend=None, default_routing=value)
            .on_conflict_do_update(
                index_elements=[DecisionSettings.tenant_id],
                set_={"default_routing": value, "updated_at": func.now()},
            )
        )
        await self._delete_if_empty(session, tenant_id)

    async def _delete_if_empty(self, session: AsyncSession, tenant_id: str) -> None:
        await session.execute(
            delete(DecisionSettings).where(
                DecisionSettings.tenant_id == tenant_id,
                DecisionSettings.backend.is_(None),
                DecisionSettings.default_routing.is_(None),
            )
        )
        await session.flush()
