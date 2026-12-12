"""Settings for the whole server that the operator changes while it runs
(`server_settings`): one row per key, the value in the shape its key's owner
reads. No row means the setting's default.

The table belongs to no workspace, so these are read and written in a session
bound to none.

`auto_route_disabled` is the operator's switch for auto-route
(`switch-auto-route`): `{"disabled": bool, "reason": str | null}`. Every
replica reads it (`decision/gate.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import ServerSetting
from switch_core.tenant_context import no_tenant

AUTO_ROUTE_DISABLED_KEY = "auto_route_disabled"
SKILL_USAGE_COUNTED_SINCE_KEY = "skill_usage_counted_since"


@dataclass(frozen=True)
class AutoRouteSwitch:
    """Whether the operator has turned auto-route off for the whole server,
    and why. `updated_at` is None when nobody ever set it: auto-route is on."""

    disabled: bool
    reason: str | None
    updated_at: datetime | None


AUTO_ROUTE_NEVER_SET = AutoRouteSwitch(disabled=False, reason=None, updated_at=None)


def _auto_route(row: ServerSetting) -> AutoRouteSwitch:
    value: Any = row.value
    disabled = value.get("disabled") if isinstance(value, dict) else None
    reason = value.get("reason") if isinstance(value, dict) else None
    if not isinstance(disabled, bool) or not (
        reason is None or isinstance(reason, str)
    ):
        raise ValueError(
            f"server_settings[{AUTO_ROUTE_DISABLED_KEY!r}] holds {value!r}, not "
            '{"disabled": true|false, "reason": text|null}'
        )
    return AutoRouteSwitch(disabled=disabled, reason=reason, updated_at=row.updated_at)


class ServerSettingsStore:
    async def get(self, session: AsyncSession, key: str) -> ServerSetting | None:
        result = await session.execute(
            select(ServerSetting)
            .where(ServerSetting.key == key)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def put(
        self, session: AsyncSession, key: str, value: dict[str, Any]
    ) -> ServerSetting:
        """Write `key`'s value, replacing any there."""
        await session.execute(
            insert(ServerSetting)
            .values(key=key, value=value)
            .on_conflict_do_update(
                index_elements=[ServerSetting.key],
                set_={"value": value, "updated_at": func.now()},
            )
        )
        await session.flush()
        saved = await self.get(session, key)
        assert saved is not None
        return saved

    async def auto_route(self, session: AsyncSession) -> AutoRouteSwitch:
        """The operator's auto-route switch. A stored value of another shape
        raises rather than reading as either on or off."""
        row = await self.get(session, AUTO_ROUTE_DISABLED_KEY)
        return AUTO_ROUTE_NEVER_SET if row is None else _auto_route(row)

    async def set_auto_route(
        self, session: AsyncSession, *, disabled: bool, reason: str | None
    ) -> AutoRouteSwitch:
        row = await self.put(
            session,
            AUTO_ROUTE_DISABLED_KEY,
            {"disabled": disabled, "reason": reason},
        )
        return _auto_route(row)

    async def ensure_skill_usage_counted_since(
        self, session: AsyncSession, *, now: datetime | None = None
    ) -> tuple[datetime, bool]:
        """Return `(started_at, inserted)` for when skill usage counting began.

        Stored once in `server_settings['skill_usage_counted_since']` using
        `ON CONFLICT DO NOTHING` so replicas never overwrite the initial
        timestamp and subsequent reads issue zero writes.
        """
        row = await self.get(session, SKILL_USAGE_COUNTED_SINCE_KEY)
        if row is not None and isinstance(row.value, dict):
            raw = row.value.get("started_at")
            if isinstance(raw, str):
                try:
                    return datetime.fromisoformat(raw).astimezone(UTC), False
                except ValueError:
                    pass
        ts = (now or datetime.now(UTC)).astimezone(UTC)
        await session.execute(
            insert(ServerSetting)
            .values(
                key=SKILL_USAGE_COUNTED_SINCE_KEY,
                value={"started_at": ts.isoformat()},
            )
            .on_conflict_do_nothing(index_elements=[ServerSetting.key])
        )
        await session.flush()
        saved = await self.get(session, SKILL_USAGE_COUNTED_SINCE_KEY)
        if saved is not None and isinstance(saved.value, dict):
            raw = saved.value.get("started_at")
            if isinstance(raw, str):
                try:
                    return datetime.fromisoformat(raw).astimezone(UTC), True
                except ValueError:
                    pass
        return ts, True


async def ensure_skill_usage_counted_since_unscoped(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> datetime:
    """Read or stamp `server_settings['skill_usage_counted_since']` in a
    `no_tenant()` session, as `server_settings` belongs to no workspace."""
    with no_tenant():
        async with session_factory() as session:
            (
                started_at,
                inserted,
            ) = await ServerSettingsStore().ensure_skill_usage_counted_since(
                session, now=now
            )
            if inserted:
                await session.commit()
            return started_at
