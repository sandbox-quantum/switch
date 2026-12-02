"""The box limits with a box per person per workspace, against Postgres.

- `HOSTED_BOXES_PER_PERSON`: at most that many live boxes for one person,
  one in each of that many workspaces; a new one past it is refused at once,
  with a code and the limit for Console to word.
- `HOSTED_LAUNCH_CAPACITY_PER_WORKSPACE`: counts the boxes of that workspace
  only, so a person's boxes elsewhere never use up this one's.
- The server-wide capacity counts every live box, a person's second included.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from switch_core.config import SwitchConfig
from switch_core.db.models import TenantMember, User, require_tenant_id
from switch_core.db.stores import hosted_machine_store
from switch_core.db.stores.hosted_machine_store import (
    PERSON_BOXES_FULL,
    WORKSPACE_MACHINES_FULL,
    CloudMachineConflict,
    PersonBoxesFull,
    _refuse_if_person_full,
    _refuse_if_workspace_full,
)
from switch_core.gateway import hosted_machines
from switch_core.gateway.auth import get_current_user
from switch_core.observability.catalogue import HOSTED_CLAIM_REFUSED
from switch_core.observability.metrics import MetricsRegistry
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.test_cloud_controller_machines import (
    _metric_points,
    hosted_metrics,  # noqa: F401  (fixture)
)
from tests.switch_core.gateway.test_hosted_controller import (  # noqa: F401
    controller_app,
    update_machine,
)
from tests.switch_core.hosted_machine_helpers import add_tenant, seed_machine

WORKSPACES = ("ws-a", "ws-b", "ws-c")


async def _person(factory, name: str, workspaces: tuple[str, ...]) -> str:
    async with factory() as session:
        user = User(
            name=name, email=f"{name}@example.com", role="user", password_hash="x"
        )
        session.add(user)
        await session.flush()
        for tenant_id in workspaces:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="member")
            )
        await session.commit()
        return user.id


async def _workspaces(factory) -> None:
    async with factory() as session:
        for tenant_id in WORKSPACES:
            await add_tenant(session, tenant_id)
        await session.commit()


async def _box_in(factory, owner_id: str, tenant_id: str, state: str = "ready") -> str:
    with tenant_scope(tenant_id):
        async with factory() as session:
            machine = await seed_machine(
                session,
                owner_id=owner_id,
                state=state,
                desired_state="running",
                stop_reason=None,
                revision=1,
                backend="box",
            )
            await session.commit()
            return machine.id


async def _person_full(factory, owner_id: str, per_person: int) -> None:
    async with factory() as session:
        await _refuse_if_person_full(session, owner_id, per_person)


async def _workspace_full(factory, tenant_id: str, per_workspace: int) -> None:
    with tenant_scope(tenant_id):
        async with factory() as session:
            await _refuse_if_workspace_full(session, per_workspace)


# ── one person, several workspaces ──


async def test_a_person_at_their_box_limit_is_refused_a_new_one_at_once(
    controller_app,  # noqa: F811
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    """Boxes in 3 workspaces against a limit of 3: the next one is refused
    with the code and the limit, counted with a fixed word only. Under it,
    the claim goes ahead."""
    factory = controller_app.factory
    await _workspaces(factory)
    ada = await _person(factory, "ada", WORKSPACES)
    for tenant_id in WORKSPACES[:2]:
        await _box_in(factory, ada, tenant_id)
    await _person_full(factory, ada, 3)  # two of three: goes ahead
    await _box_in(factory, ada, WORKSPACES[2])
    with pytest.raises(PersonBoxesFull) as refused:
        await _person_full(factory, ada, 3)
    assert refused.value.code == PERSON_BOXES_FULL
    assert refused.value.limit == 3
    assert "in 3 workspaces" in str(refused.value)
    assert isinstance(refused.value, CloudMachineConflict)
    assert _metric_points(hosted_metrics, HOSTED_CLAIM_REFUSED.name) == [
        ({"reason": "person_full"}, 1.0)
    ]


async def test_only_live_boxes_count_towards_a_persons_limit(
    controller_app,  # noqa: F811
) -> None:
    """A deleted box and a v1 machine don't count: only the live boxes."""
    factory = controller_app.factory
    await _workspaces(factory)
    ada = await _person(factory, "ada", WORKSPACES)
    await _box_in(factory, ada, WORKSPACES[0])
    await _box_in(factory, ada, WORKSPACES[1], state="deleted")
    await _person_full(factory, ada, 2)


async def test_another_persons_boxes_never_count_towards_mine(
    controller_app,  # noqa: F811
) -> None:
    factory = controller_app.factory
    await _workspaces(factory)
    ada = await _person(factory, "ada", WORKSPACES)
    bea = await _person(factory, "bea", WORKSPACES)
    for tenant_id in WORKSPACES:
        await _box_in(factory, bea, tenant_id)
    await _person_full(factory, ada, 1)


async def test_zero_means_no_per_person_limit(controller_app) -> None:  # noqa: F811
    factory = controller_app.factory
    await _workspaces(factory)
    ada = await _person(factory, "ada", WORKSPACES)
    for tenant_id in WORKSPACES:
        await _box_in(factory, ada, tenant_id)
    await _person_full(factory, ada, 0)


async def test_a_persons_boxes_elsewhere_never_use_up_this_workspaces_limit(
    controller_app,  # noqa: F811
) -> None:
    """The per-workspace limit counts that workspace's boxes only: Ada's
    boxes in B and C leave A's one slot free, and Bea's box in A fills it."""
    factory = controller_app.factory
    await _workspaces(factory)
    ada = await _person(factory, "ada", WORKSPACES)
    bea = await _person(factory, "bea", WORKSPACES)
    for tenant_id in WORKSPACES[1:]:
        await _box_in(factory, ada, tenant_id)
    await _workspace_full(factory, WORKSPACES[0], 1)
    await _box_in(factory, bea, WORKSPACES[0])
    with pytest.raises(CloudMachineConflict) as refused:
        await _workspace_full(factory, WORKSPACES[0], 1)
    assert str(refused.value) == WORKSPACE_MACHINES_FULL
    # B and C are each at one box too.
    for tenant_id in WORKSPACES[1:]:
        with pytest.raises(CloudMachineConflict):
            await _workspace_full(factory, tenant_id, 1)


async def test_a_persons_second_box_counts_towards_the_server_wide_capacity(
    controller_app,  # noqa: F811
) -> None:
    """The fixture's own box and Ada's two make three live boxes: a server
    with room for three refuses the next person's new box."""
    factory = controller_app.factory
    await _workspaces(factory)
    await hosted_machines_update_backend(controller_app)
    ada = await _person(factory, "ada", WORKSPACES)
    for tenant_id in WORKSPACES[:2]:
        await _box_in(factory, ada, tenant_id)
    app = controller_app
    app.config.hosted_launch_capacity = 3
    app.config.hosted_launch_capacity_per_workspace = 0
    app.config.hosted_boxes_per_person = 0
    bea = await _person(factory, "bea", (require_tenant_id(),))
    refused = await _claim_as(app, bea)
    assert refused.status_code == 409
    assert refused.json() == {"detail": hosted_machine_store.MACHINES_FULL}


# ── the route ──


async def test_the_ensure_route_answers_the_code_and_the_limit(
    controller_app,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Console words the refusal itself, by code, with the real limit."""

    async def refuse(*_args, **_kwargs):
        raise PersonBoxesFull(8)

    monkeypatch.setattr(hosted_machines, "ensure_machine", refuse)
    answer = await _claim_as(controller_app, controller_app.owner_id)
    assert answer.status_code == 409
    body = answer.json()
    assert body["code"] == "person_boxes_full"
    assert body["max"] == 8
    assert body["detail"].startswith("You have a cloud box in 8 workspaces")


async def _claim_as(app, user_id: str):
    fastapi_app = app.client._transport.app
    fastapi_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=user_id
    )
    return await app.client.post("/hosted-machines/ensure")


async def hosted_machines_update_backend(app) -> None:
    """The fixture's machine as a box of the bound workspace."""
    await update_machine(
        app.factory, app.machine_id, backend="box", tenant_id=require_tenant_id()
    )


def test_a_person_may_have_three_boxes_by_default() -> None:
    # One box per workspace, every box the same size, and at most three for one
    # person across all their workspaces unless a deployment sets otherwise.
    assert SwitchConfig.model_fields["hosted_boxes_per_person"].default == 3
