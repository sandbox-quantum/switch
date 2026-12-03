"""The login check sweep: expire every check left open past `CHECK_LOGIN_TTL`
and cut the sealed copy from every finished one, on every controller, so a
check on a box that never polls again (asleep, or gone) holds it no longer
than that. Run from the hosted sweep, with no tenant bound."""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_operation_store import (
    AgentControllerOperationStore,
)
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.management.service import CHECK_LOGIN_KIND, CHECK_LOGIN_TTL

logger = logging.getLogger(__name__)


async def sweep_login_checks(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    """One pass over every workspace, each bound before it is touched, in a
    transaction of its own. One that fails is logged and leaves the others
    to run."""
    store = AgentControllerOperationStore()
    for tenant_id in await all_tenant_ids(session_factory):
        try:
            async with tenant_session(session_factory, tenant_id) as session:
                expired, cut = await store.cut_sealed(
                    session, tenant_id, CHECK_LOGIN_KIND, now - CHECK_LOGIN_TTL
                )
                await session.commit()
        except Exception:
            logger.exception("Login check sweep failed for workspace %s", tenant_id)
            continue
        if expired or cut:
            logger.info(
                "Login checks in workspace %s: expired %d left open past %s, "
                "cut the sealed login from %d",
                tenant_id,
                expired,
                CHECK_LOGIN_TTL,
                cut,
            )
