"""`OrganizationStore.create` tells each unique conflict apart. The tests use
real Postgres through the restricted role."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from switch_core.db.models import Organization
from switch_core.db.session_scope import organization_session
from switch_core.db.stores.organization_store import (
    OrganizationCustomerTaken,
    OrganizationStore,
)
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def test_a_customer_another_organization_holds_is_refused(
    rls_harness: RLSHarness,
) -> None:
    customer = f"ten_{uuid.uuid4()}"
    async with rls_harness.owner() as session:
        session.add(
            Organization(
                id=_id("org"),
                slug=_id("slug"),
                name="First",
                workos_organization_id=_id("org_workos"),
                customer_id=customer,
            )
        )
        await session.commit()
    second = Organization(
        id=_id("org"),
        slug=_id("slug"),
        name="Second",
        workos_organization_id=_id("org_workos"),
        customer_id=customer,
    )

    async with organization_session(rls_harness.restricted, second.id) as session:
        with pytest.raises(OrganizationCustomerTaken) as refused:
            await OrganizationStore().create(session, second)

    assert refused.value.customer_id == customer
    async with rls_harness.owner() as session:
        names = list(
            await session.scalars(
                select(Organization.name).where(Organization.customer_id == customer)
            )
        )
    assert names == ["First"]
