"""The hosted sweep's pass over login checks, on every workspace with one due.

A check on a box that never polls again (asleep, or gone) would otherwise
hold its sealed login for ever. The hosted sweep binds no tenant, and the
writes need one, so `tenants_with_login_checks_to_sweep` names the workspaces
with a check to expire or cut and each is swept bound to it. Its own module so
that the exemption allowlist (`test_tenant_exemption_allowlist.py`) names this
pass rather than the whole management service.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_operation_store import (
    AgentControllerOperationStore,
)
from switch_core.db.tenant_lookup import tenants_with_login_checks_to_sweep
from switch_core.management.service import CHECK_LOGIN_KIND, CHECK_LOGIN_TTL

logger = logging.getLogger(__name__)


async def sweep_login_checks(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    """Expire every check left open past `CHECK_LOGIN_TTL` and cut the sealed
    copy from every finished one, on every controller: so a check on a box
    that never polls again (asleep, or gone) holds it no longer than that.
    From the hosted sweep, which binds no tenant: a lookup names the
    workspaces with a check to expire or cut, and each is swept in a
    transaction of its own, bound to it, as the policy requires."""
    cutoff = now - CHECK_LOGIN_TTL
    store = AgentControllerOperationStore()
    for tenant_id in await tenants_with_login_checks_to_sweep(
        session_factory, CHECK_LOGIN_KIND, cutoff
    ):
        try:
            async with tenant_session(session_factory, tenant_id) as session:
                expired, cut = await store.cut_sealed(
                    session, tenant_id, CHECK_LOGIN_KIND, cutoff
                )
                await session.commit()
        except Exception:
            # One workspace's failure must not keep the others' sealed logins.
            logger.exception("Login checks: sweep failed in tenant %s", tenant_id)
            continue
        if expired or cut:
            logger.info(
                "Login checks: expired %d left open past %s, cut the sealed "
                "login from %d, in tenant %s",
                expired,
                CHECK_LOGIN_TTL,
                cut,
                tenant_id,
            )
