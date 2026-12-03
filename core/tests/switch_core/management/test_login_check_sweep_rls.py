"""The login check sweep as a deployment runs it: on a role row-level security
applies to, from the hosted sweep, with no tenant bound."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from switch_core.db.models import (
    AgentController,
    AgentControllerOperation,
    Tenant,
    User,
)
from switch_core.management.service import (
    CHECK_LOGIN_KIND,
    CHECK_LOGIN_TTL,
    sweep_login_checks,
)
from switch_core.tenant_context import no_tenant, tenant_scope
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


async def _workspace_with_checks(rls_harness: RLSHarness) -> str:
    """A workspace holding one check left open past its time and one finished
    check still carrying its sealed login."""
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    async with rls_harness.owner() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        session.add(
            User(
                id=user_id, name="Ada", email=f"{user_id}@example.invalid", role="user"
            )
        )
        await session.commit()
    with tenant_scope(tenant_id):
        async with rls_harness.owner() as session:
            controller = AgentController(owner_id=user_id, name="box", kind="ec2")
            session.add(controller)
            await session.flush()
            for state in ("pending", "succeeded"):
                session.add(
                    AgentControllerOperation(
                        controller_id=controller.id,
                        kind=CHECK_LOGIN_KIND,
                        params={"provider": "codex", "sealed": "ciphertext"},
                        state=state,
                        created_by=user_id,
                        created_at=NOW - CHECK_LOGIN_TTL - timedelta(minutes=1),
                    )
                )
            await session.commit()
    return tenant_id


async def test_the_sweep_reaches_every_workspace_on_the_restricted_role(
    rls_harness: RLSHarness,
) -> None:
    tenants = [await _workspace_with_checks(rls_harness) for _ in range(2)]

    with no_tenant():
        await sweep_login_checks(rls_harness.restricted, NOW)

    for tenant_id in tenants:
        with tenant_scope(tenant_id):
            async with rls_harness.owner() as session:
                rows = (
                    await session.execute(
                        select(
                            AgentControllerOperation.state,
                            AgentControllerOperation.params,
                        )
                        .where(AgentControllerOperation.tenant_id == tenant_id)
                        .order_by(AgentControllerOperation.state)
                    )
                ).all()
        assert [(state, params) for state, params in rows] == [
            ("expired", {"provider": "codex"}),
            ("succeeded", {"provider": "codex"}),
        ]
