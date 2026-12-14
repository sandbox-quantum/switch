"""The hosted-controller routes: listing and sweeping cloud machines, preparing
one to boot (the controller it enrolled as, or a one-time code to enroll with),
and recording what the operator controller observed of it."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentDefinition,
    CloudMachine,
    MachineWorkspace,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineStore,
    lock_claims,
    workspace_on,
)
from switch_core.gateway import hosted_controller, hosted_sweep
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.cloud_controllers import (
    controller_machine_idle,
    controller_reports,
    enroll_revoked_again,
    record_controller_status,
    set_cloud_enrollment,
    wake_controller_machine,
)
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
)
from switch_core.gateway.hosted_controller import router
from switch_core.gateway.hosted_machines import router as machines_router
from switch_core.keys import Keyring
from switch_core.logging_context import STRUCTURED_FIELDS
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import tenant_scope
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    add_workspace,
    box_takes_its_workspace,
    link_controller,
    no_revoke,
    place_managed_agent,
    seed_machine,
)
from tests.switch_core.statement_counts import StatementCounts
from tests.telemetry_records import recording_telemetry

TEST_KEYRING = Keyring.parse("test:" + "x" * 40, legacy_secret=None)

TOKEN = "SYNTHETIC-CONTROLLER-CREDENTIAL-FOR-TESTS"
HEADERS = {"Authorization": "Bearer " + TOKEN}
FIXTURES = Path(__file__).parent.parent / "fixtures" / "hosted_machines"
MACHINE_ITEM_KEYS = {
    "machine_id",
    "state",
    "desired_state",
    "revision",
    "data_volume_id",
    "retain_until",
    "expedite_deletion",
    "bundle_revision",
    "backend",
}


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class FakeEnrollment:
    """Agent management's side of enrollment: mints a fresh code per call,
    noting the workspace it was minted in and the workspace row it is for."""

    def __init__(self) -> None:
        self.minted: list[tuple[str, str]] = []
        #: Codes a test has made unusable (expired or used), and codes Core retired.
        self.dead: set[str] = set()
        self.retired: list[str] = []
        #: Controllers Core revoked, and those it announced.
        self.revoked: list[str] = []
        self.announced: list[str] = []

    async def machine_enrollment_code(
        self, session: AsyncSession, workspace: MachineWorkspace, now: datetime
    ) -> str:
        self.minted.append((require_tenant_id(), workspace.id))
        return f"swce_synthetic-{len(self.minted)}"

    async def machine_enrollment_code_live(
        self, session: AsyncSession, code: str, now: datetime
    ) -> bool:
        return code not in self.dead and code not in self.retired

    async def retire_machine_enrollment_code(
        self, session: AsyncSession, code: str
    ) -> None:
        self.retired.append(code)

    async def revoke_machine_controller(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        self.revoked.append(controller_id)

    def announce_revoked(self, controller_ids: list[str]) -> None:
        self.announced.extend(controller_ids)


@dataclass
class ControllerApp:
    client: httpx.AsyncClient
    factory: async_sessionmaker[AsyncSession]
    machine_id: str
    #: The machine's row in the bound workspace (tenant zero).
    workspace_id: str
    owner_id: str
    config: SimpleNamespace
    settings: HostedControllerSettings
    enrollment: FakeEnrollment


@pytest.fixture
async def controller_app(session_factory):
    """A member's queued cloud machine, behind the hosted-controller and the
    owner's hosted-machines routes."""
    async with session_factory() as session:
        owner = User(
            name="owner", email="owner@example.com", role="user", password_hash="x"
        )
        session.add(owner)
        await session.flush()
        session.add(
            TenantMember(tenant_id=require_tenant_id(), user_id=owner.id, role="member")
        )
        machine = await seed_machine(
            session,
            owner_id=owner.id,
            state="queued",
            desired_state="running",
            stop_reason=None,
            revision=1,
        )
        workspace = await workspace_on(session, machine.id)
        assert workspace is not None
        await session.commit()
    settings = HostedControllerSettings(
        allowed_tenant_ids=[require_tenant_id()],
        # Every account in it: an unset list is nobody, and "*" says everyone.
        allowed_user_ids=["*"],
        token=TOKEN,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )
    config = SimpleNamespace(
        keyring=TEST_KEYRING,
        hosted_idle_stop_minutes=0,
        hosted_disk_retention_days=7,
        # No onboarding grace unless a test asks: today's rules.
        hosted_onboarding_grace_hours=0,
        hosted_launch_capacity=2,
        hosted_agents_enabled=True,
        # The rest of what a claim reads, at `SwitchConfig`'s defaults.
        hosted_launch_capacity_per_workspace=0,
        hosted_boxes_per_person=0,
        hosted_pool_size=0,
        hosted_provisions_per_minute=5,
        hosted_box_ceiling=50,
    )
    app = FastAPI()
    app.state.hosted_controller_settings = settings
    app.include_router(router)
    app.include_router(machines_router)

    async def session():
        async with session_factory() as opened:
            yield opened

    async def current_user():
        return owner

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_config] = lambda: config
    app.dependency_overrides[get_current_user] = current_user
    enrollment = FakeEnrollment()
    set_cloud_enrollment(enrollment)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://switch.example.com",
        ) as client:
            yield ControllerApp(
                client=client,
                factory=session_factory,
                machine_id=machine.id,
                workspace_id=workspace.id,
                owner_id=owner.id,
                config=config,
                settings=settings,
                enrollment=enrollment,
            )
    finally:
        set_cloud_enrollment(None)


async def machine_of(factory, machine_id: str) -> CloudMachine:
    async with factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        return machine


async def workspace_of(factory, machine_id: str) -> MachineWorkspace:
    """The bound workspace's row on the machine."""
    async with factory() as session:
        workspace = await workspace_on(session, machine_id)
        assert workspace is not None
        return workspace


async def update_machine(factory, machine_id: str, **values) -> None:
    async with factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        for key, value in values.items():
            setattr(machine, key, value)
        await box_takes_its_workspace(factory, machine)
        await session.commit()


async def enrolled(app: ControllerApp, *, agents: int) -> tuple[str, list[str]]:
    """Link the machine to the controller it enrolled as in the bound
    workspace, with `agents` managed agents placed on it; the controller and
    agent ids."""
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        controller = await link_controller(session, machine)
        placed = [
            await place_managed_agent(
                session,
                owner_id=app.owner_id,
                controller_id=controller.id,
                name=f"agent-{index}",
            )
            for index in range(agents)
        ]
        await session.commit()
        return controller.id, [definition.agent_id for definition in placed]


async def report_status(app: ControllerApp, controller_id: str, **reading) -> None:
    """A status report from the machine's controller in the bound workspace."""
    async with app.factory() as session:
        await record_controller_status(session, controller_id, reading)
        await session.commit()


@dataclass
class Joined:
    tenant_id: str
    workspace_id: str
    controller_id: str | None
    agent_ids: list[str]


async def join_workspace(
    app: ControllerApp, tenant_id: str, *, agents: int | None, member: bool
) -> Joined:
    """Another workspace on the owner's machine, joined after the first: the
    owner a member there when `member`, its controller enrolled with `agents`
    placed on it unless `agents` is None."""
    async with app.factory() as session:
        await add_tenant(session, tenant_id)
        await session.commit()
    with tenant_scope(tenant_id):
        async with app.factory() as session:
            if member:
                session.add(
                    TenantMember(
                        tenant_id=tenant_id, user_id=app.owner_id, role="member"
                    )
                )
            machine = await session.get(CloudMachine, app.machine_id)
            assert machine is not None
            workspace = await add_workspace(
                session, machine, created_at=datetime.now(UTC) + timedelta(seconds=1)
            )
            controller_id = None
            placed = []
            if agents is not None:
                controller = await link_controller(session, machine)
                controller_id = controller.id
                placed = [
                    await place_managed_agent(
                        session,
                        owner_id=app.owner_id,
                        controller_id=controller.id,
                        name=f"{tenant_id}-agent-{index}",
                    )
                    for index in range(agents)
                ]
            await session.commit()
    return Joined(
        tenant_id=tenant_id,
        workspace_id=workspace.id,
        controller_id=controller_id,
        agent_ids=[definition.agent_id for definition in placed],
    )


async def list_machines(client) -> list[dict]:
    response = await client.get("/hosted-controller/machines", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["machines"]


async def listed(client, machine_id: str) -> dict:
    return {item["machine_id"]: item for item in await list_machines(client)}[
        machine_id
    ]


async def swept(app: ControllerApp) -> list[dict]:
    """Core's own pass of the sweep (`hosted_sweep`), then the controller's
    list: the controller's poll itself sweeps nothing."""
    assert await hosted_sweep.sweep_once(app.factory, app.config, lambda: app.settings)
    return await list_machines(app.client)


async def swept_one(app: ControllerApp, machine_id: str) -> dict:
    return {item["machine_id"]: item for item in await swept(app)}[machine_id]


async def test_a_poll_sweeps_nothing_and_reads_the_machines_once(
    controller_app, statement_counts: StatementCounts, monkeypatch
):
    """The sweep runs in Core's own loop, so a controller polling every few
    seconds costs one read of the machines, however many there are."""

    async def no_sweep(*_args, **_kwargs):
        raise AssertionError("the poll swept")

    monkeypatch.setattr(hosted_controller, "sweep_hosted_machines", no_sweep)
    with statement_counts.scope("a poll") as poll:
        [item] = await list_machines(controller_app.client)
    assert item["machine_id"] == controller_app.machine_id
    reads = [sql for sql in poll.statements if "FROM cloud_machines" in sql]
    assert len(reads) == 1, poll.statements


async def observe(client, machine_id: str, **body) -> dict:
    response = await client.post(
        f"/hosted-controller/machines/{machine_id}/observation",
        headers=HEADERS,
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def prepare(client, machine_id: str) -> httpx.Response:
    return await client.post(
        f"/hosted-controller/machines/{machine_id}/prepare", headers=HEADERS, json={}
    )


async def test_controller_requires_its_own_credential(controller_app):
    app = controller_app
    for method, path, body in (
        ("GET", "/hosted-controller/machines", None),
        ("POST", f"/hosted-controller/machines/{app.machine_id}/prepare", {}),
        (
            "POST",
            f"/hosted-controller/machines/{app.machine_id}/observation",
            {"state": "running", "revision": 1},
        ),
    ):
        for token in (None, "Bearer wrong"):
            response = await app.client.request(
                method,
                path,
                headers={} if token is None else {"Authorization": token},
                json=body,
            )
            assert response.status_code == 401
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.state == "queued"
    assert (
        await workspace_of(app.factory, app.machine_id)
    ).enrollment_code_revision is None
    assert app.enrollment.minted == []


async def test_routes_are_unavailable_without_controller_settings(controller_app):
    app = controller_app
    app.client._transport.app.state.hosted_controller_settings = None
    response = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert response.status_code == 503
    assert response.json() == {"detail": "This server does not support cloud agents."}


async def test_machines_lists_every_live_machine_with_the_contract_keys(
    controller_app,
):
    app = controller_app
    async with app.factory() as session:
        gone = await seed_machine(
            session,
            owner_id=app.owner_id,
            state="deleted",
            desired_state="deleted",
            stop_reason=None,
            revision=3,
        )
        await session.commit()
    items = await list_machines(app.client)
    assert [item["machine_id"] for item in items] == [app.machine_id]
    assert gone.id not in {item["machine_id"] for item in items}
    assert set(items[0]) == MACHINE_ITEM_KEYS
    [contract] = fixture("machines_response.json")["machines"]
    assert set(contract) == MACHINE_ITEM_KEYS
    assert items[0] == {
        "machine_id": app.machine_id,
        "state": "queued",
        "desired_state": "running",
        "revision": 1,
        "data_volume_id": None,
        "retain_until": None,
        "expedite_deletion": False,
        "bundle_revision": 1,
        "backend": "vm",
    }


async def test_queued_machine_times_out_with_an_actionable_error(controller_app):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        updated_at=datetime.now(UTC) - timedelta(minutes=11),
    )
    [item] = await swept(app)
    assert item["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error_code == "machine_connect_timeout"
    assert "10 minutes" in saved.error
    assert "Retry" in saved.error


async def test_recent_queued_machine_is_left_alone(controller_app):
    [item] = await list_machines(controller_app.client)
    assert item["state"] == "queued"


async def test_running_machine_that_never_connects_times_out(controller_app):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        running_observed_at=datetime.now(UTC) - timedelta(minutes=11),
    )
    [item] = await swept(app)
    assert item["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error_code == "machine_connect_timeout"
    assert "did not connect to Switch within 10 minutes" in saved.error


async def test_a_status_report_since_the_running_observation_stops_the_timeout(
    controller_app,
):
    app = controller_app
    observed = datetime.now(UTC) - timedelta(minutes=11)
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        running_observed_at=observed,
        heartbeat_at=observed + timedelta(minutes=1),
    )
    [item] = await list_machines(app.client)
    assert item["state"] == "provisioning"


async def test_connect_timeout_counts_from_the_running_observation(controller_app):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        updated_at=datetime.now(UTC) - timedelta(minutes=30),
        running_observed_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    [item] = await list_machines(app.client)
    assert item["state"] == "provisioning"


async def test_provisioning_machine_never_observed_running_times_out(controller_app):
    app = controller_app
    before = datetime.now(UTC)
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        updated_at=before - timedelta(minutes=11),
    )
    [item] = await swept(app)
    assert item["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error_code == "machine_connect_timeout"
    assert (
        saved.error
        == "The cloud machine did not start within 10 minutes. Retry it in Switch Console, or contact your administrator if it still cannot start."
    )
    assert saved.updated_at >= before


async def test_recent_provisioning_machine_is_left_alone(controller_app):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        updated_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    [item] = await list_machines(app.client)
    assert item["state"] == "provisioning"


async def test_retention_sweep_deletes_an_expired_retained_machine(controller_app):
    app = controller_app
    expired = datetime.now(UTC) - timedelta(seconds=1)
    await update_machine(
        app.factory,
        app.machine_id,
        state="retained",
        desired_state="retained",
        retain_until=expired,
        revision=3,
    )
    [item] = await swept(app)
    assert item["desired_state"] == "deleted"
    assert item["revision"] == 4
    assert item["retain_until"] == expired.isoformat()


async def test_retention_sweep_deletes_an_expired_retained_box_reported_stopped(
    controller_app,
):
    """The box scaler reports a retained box held at 0 as `stopped`, never
    `retained`: past its retention it is deleted all the same, or retained boxes
    pile up and fill the workspace's machine limit."""
    app = controller_app
    expired = datetime.now(UTC) - timedelta(seconds=1)
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="stopped",
        desired_state="retained",
        retain_until=expired,
        revision=3,
    )
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("deleted", 4)


async def test_retention_sweep_keeps_a_stopped_retained_box_inside_its_window(
    controller_app,
):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="stopped",
        desired_state="retained",
        retain_until=datetime.now(UTC) + timedelta(days=3),
        revision=3,
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("retained", 3)


async def test_retention_sweep_waits_for_a_retained_box_to_stop(controller_app):
    """A retained box still up is deleted only once the scaler has it at 0."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="ready",
        desired_state="retained",
        retain_until=datetime.now(UTC) - timedelta(seconds=1),
        revision=3,
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("retained", 3)


async def test_retention_sweep_keeps_an_administrator_held_stopped_box(controller_app):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="stopped",
        desired_state="retained",
        stop_reason="admin",
        retain_until=datetime.now(UTC) - timedelta(seconds=1),
        revision=3,
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("retained", 3)


async def test_retention_sweep_keeps_a_machine_inside_its_window(controller_app):
    app = controller_app
    until = datetime.now(UTC) + timedelta(days=3)
    await update_machine(
        app.factory,
        app.machine_id,
        state="retained",
        desired_state="retained",
        retain_until=until,
        revision=3,
    )
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "retained"
    assert item["revision"] == 3
    assert item["retain_until"] == until.isoformat()


@pytest.mark.parametrize("state", ["retained", "error"])
async def test_retention_sweep_keeps_the_disk_of_a_machine_an_administrator_holds(
    controller_app, state
):
    app = controller_app
    expired = datetime.now(UTC) - timedelta(seconds=1)
    await update_machine(
        app.factory,
        app.machine_id,
        state=state,
        desired_state="retained",
        stop_reason="admin",
        retain_until=expired,
        revision=3,
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("retained", 3)


async def test_prepare_hands_over_one_enrollment_code_per_revision(controller_app):
    app = controller_app
    first = await prepare(app.client, app.machine_id)
    again = await prepare(app.client, app.machine_id)
    assert first.status_code == again.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.json() == again.json()
    body = first.json()
    contract = fixture("prepare_controller_response.json")
    assert set(body) == set(contract)
    [entry] = body["controllers"]
    assert set(entry) == set(contract["controllers"][0])
    assert body["machine_id"] == app.machine_id
    assert body["revision"] == body["bundle_revision"] == 1
    assert body["api_endpoint"] == app.settings.agent_api_endpoint
    assert entry == {
        "key": app.workspace_id,
        "id": None,
        "enrollment_code": "swce_synthetic-1",
    }
    minted = (require_tenant_id(), app.workspace_id)
    assert app.enrollment.minted == [minted]
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.state == "provisioning"
    workspace = await workspace_of(app.factory, app.machine_id)
    assert workspace.enrollment_code_revision == 1
    assert "swce_synthetic-1" not in (workspace.enrollment_code_encrypted or "")
    [item] = await list_machines(app.client)
    assert item["bundle_revision"] == 1
    assert "swce_" not in json.dumps(item)

    await update_machine(app.factory, app.machine_id, revision=2)
    rotated = (await prepare(app.client, app.machine_id)).json()
    assert rotated["revision"] == rotated["bundle_revision"] == 2
    assert rotated["controllers"] == [
        {"key": app.workspace_id, "id": None, "enrollment_code": "swce_synthetic-2"}
    ]
    assert app.enrollment.minted == [minted, minted]
    assert (
        await workspace_of(app.factory, app.machine_id)
    ).enrollment_code_revision == 2


async def test_prepare_replaces_a_dead_code_and_retires_it(controller_app):
    """A box whose first start comes after its code expired (or was used)
    gets a fresh code at the same revision, never the dead one, and the old one
    is retired so only one is live. A v2 box's (sweep row 16)."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, backend="box")
    first = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    assert first["enrollment_code"] == "swce_synthetic-1"
    again = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    assert again["enrollment_code"] == "swce_synthetic-1"  # still live: the same
    assert app.enrollment.retired == []
    app.enrollment.dead.add("swce_synthetic-1")
    fresh = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    assert fresh["enrollment_code"] == "swce_synthetic-2"
    assert app.enrollment.retired == ["swce_synthetic-1"]
    workspace = await workspace_of(app.factory, app.machine_id)
    assert workspace.enrollment_code_revision == 1  # same revision, new code


async def test_two_prepares_at_once_mint_one_code(controller_app):
    """The machine's lock serialises them, so the
    second finds the first's code live and returns it."""
    app = controller_app
    first, second = await asyncio.gather(
        prepare(app.client, app.machine_id), prepare(app.client, app.machine_id)
    )
    assert first.status_code == second.status_code == 200
    codes = {r.json()["controllers"][0]["enrollment_code"] for r in (first, second)}
    assert codes == {"swce_synthetic-1"}
    assert len(app.enrollment.minted) == 1


async def test_a_new_revision_retires_the_previous_unused_code(controller_app):
    app = controller_app
    await update_machine(app.factory, app.machine_id, backend="box")
    await prepare(app.client, app.machine_id)
    await update_machine(app.factory, app.machine_id, revision=2)
    await prepare(app.client, app.machine_id)
    assert app.enrollment.retired == ["swce_synthetic-1"]


@pytest.mark.parametrize(("backend", "cleared"), [("box", True), ("vm", False)])
async def test_the_sweep_clears_a_spent_code_only_for_a_v2_box(
    controller_app, monkeypatch, backend: str, cleared: bool
):
    """Sweep row 17: the once-a-minute clearing of stored codes that can no
    longer enrol is a v2 box's; a v1 machine's copy is kept, as upstream. The
    fake enrolment keeps no code rows, so a stored code reads as spent."""
    from switch_core.gateway import hosted_controller

    app = controller_app
    await update_machine(app.factory, app.machine_id, backend=backend)
    await prepare(app.client, app.machine_id)
    assert (await workspace_of(app.factory, app.machine_id)).enrollment_code_encrypted
    monkeypatch.setattr(hosted_controller, "_codes_cleared_at", None)  # due now
    await swept(app)
    workspace = await workspace_of(app.factory, app.machine_id)
    assert (workspace.enrollment_code_encrypted is None) is cleared


async def test_with_a_box_cluster_a_v1_machines_code_is_reused_as_upstream(
    controller_app,
):
    """Fresh codes after expiry are a v2 box's: a v1 machine's stored code for the
    revision is handed out as it is, and nothing retired."""
    app = controller_app
    first = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    app.enrollment.dead.add(first["enrollment_code"])
    again = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    assert again["enrollment_code"] == first["enrollment_code"]
    await update_machine(app.factory, app.machine_id, revision=2)
    await prepare(app.client, app.machine_id)
    assert app.enrollment.retired == []


async def test_prepare_names_the_controller_the_machine_enrolled_as(controller_app):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=0)
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 200, response.text
    assert response.json()["controllers"] == [
        {"key": app.workspace_id, "id": controller_id, "enrollment_code": None}
    ]
    assert app.enrollment.minted == []


async def test_prepare_mints_a_code_again_once_the_controller_is_revoked(
    controller_app,
):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=0)
    async with app.factory() as session:
        controller = await session.get(AgentController, controller_id)
        controller.revoked_at = datetime.now(UTC)
        await session.commit()
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 200, response.text
    assert response.json()["controllers"] == [
        {"key": app.workspace_id, "id": None, "enrollment_code": "swce_synthetic-1"}
    ]


async def test_prepare_leaves_a_machine_past_queued_in_its_state(controller_app):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="stopped")
    assert (await prepare(app.client, app.machine_id)).status_code == 200
    assert (await machine_of(app.factory, app.machine_id)).state == "stopped"


async def test_prepare_refuses_unknown_and_deleted_machines(controller_app):
    app = controller_app
    missing = await prepare(app.client, str(uuid4()))
    assert missing.status_code == 404
    for values in (
        {"desired_state": "deleted"},
        {"state": "deleted", "desired_state": "deleted"},
    ):
        await update_machine(app.factory, app.machine_id, **values)
        deleted = await prepare(app.client, app.machine_id)
        assert deleted.status_code == 409
        assert deleted.json() == {"detail": "machine is deleted"}
    assert (
        await workspace_of(app.factory, app.machine_id)
    ).enrollment_code_revision is None
    assert app.enrollment.minted == []


async def test_prepare_for_a_departed_owner_errors_the_machine(controller_app):
    app = controller_app
    async with app.factory() as session:
        await session.delete(
            await session.get(TenantMember, (require_tenant_id(), app.owner_id))
        )
        await session.commit()
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 409
    assert "enrollment_code" not in response.text
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.state == "error"
    assert "no longer a member of any workspace it serves" in saved.error
    assert (
        await workspace_of(app.factory, app.machine_id)
    ).enrollment_code_revision is None
    assert app.enrollment.minted == []


async def test_prepare_lists_a_controller_per_workspace_oldest_first(controller_app):
    app = controller_app
    second = await join_workspace(app, "tenant-b", agents=None, member=True)
    third = await join_workspace(app, "tenant-c", agents=0, member=True)
    first = await prepare(app.client, app.machine_id)
    assert first.status_code == 200, first.text
    assert first.json()["controllers"] == [
        {"key": app.workspace_id, "id": None, "enrollment_code": "swce_synthetic-1"},
        {
            "key": second.workspace_id,
            "id": None,
            "enrollment_code": "swce_synthetic-2",
        },
        {"key": third.workspace_id, "id": third.controller_id, "enrollment_code": None},
    ]
    # Each code is minted in the workspace whose controller enrolls with it.
    assert app.enrollment.minted == [
        (TENANT_ZERO_ID, app.workspace_id),
        ("tenant-b", second.workspace_id),
    ]
    with tenant_scope("tenant-b"):
        assert (
            await workspace_of(app.factory, app.machine_id)
        ).enrollment_code_revision == 1
    again = await prepare(app.client, app.machine_id)
    assert again.json() == first.json()
    assert len(app.enrollment.minted) == 2


async def test_prepare_skips_a_workspace_its_owner_left(controller_app):
    app = controller_app
    left = await join_workspace(app, "tenant-b", agents=None, member=False)
    stayed = await join_workspace(app, "tenant-c", agents=None, member=True)
    async with app.factory() as session:
        await session.delete(
            await session.get(TenantMember, (TENANT_ZERO_ID, app.owner_id))
        )
        await session.commit()
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 200, response.text
    assert response.json()["controllers"] == [
        {"key": stayed.workspace_id, "id": None, "enrollment_code": "swce_synthetic-1"}
    ]
    assert app.enrollment.minted == [("tenant-c", stayed.workspace_id)]
    saved = await machine_of(app.factory, app.machine_id)
    assert (saved.state, saved.error) == ("provisioning", None)
    with tenant_scope(left.tenant_id):
        assert (
            await workspace_of(app.factory, app.machine_id)
        ).enrollment_code_revision is None


async def test_each_workspace_s_controller_reports_on_its_own(controller_app):
    app = controller_app
    here, _ = await enrolled(app, agents=0)
    there = await join_workspace(app, "tenant-b", agents=0, member=True)
    await report_status(app, here, sessions_running=0, disk_free_bytes=1)
    with tenant_scope(there.tenant_id):
        await report_status(app, there.controller_id, sessions_running=3)
    machine = await machine_of(app.factory, app.machine_id)
    reports = controller_reports(machine)
    assert set(reports) == {app.workspace_id, there.workspace_id}
    assert (
        reports[app.workspace_id]["sessions_running"],
        reports[there.workspace_id]["sessions_running"],
    ) == (0, 3)
    now = datetime.now(UTC)
    assert not controller_machine_idle(machine, timedelta(0), now)
    with tenant_scope(there.tenant_id):
        await report_status(app, there.controller_id, sessions_running=0)
    machine = await machine_of(app.factory, app.machine_id)
    assert not controller_machine_idle(machine, timedelta(0), datetime.now(UTC))
    await report_status(app, here, sessions_running=0, disk_free_bytes=1)
    machine = await machine_of(app.factory, app.machine_id)
    assert controller_machine_idle(machine, timedelta(0), datetime.now(UTC))


async def test_a_message_after_the_last_report_keeps_the_machine_busy(controller_app):
    app = controller_app
    controller_id = await _idle_ready(app, minutes=30)
    machine = await machine_of(app.factory, app.machine_id)
    assert controller_machine_idle(machine, timedelta(0), datetime.now(UTC))
    async with app.factory() as session:
        await wake_controller_machine(
            session, controller_id, datetime.now(UTC), "message"
        )
        await session.commit()
    machine = await machine_of(app.factory, app.machine_id)
    assert not controller_machine_idle(machine, timedelta(0), datetime.now(UTC))
    await report_status(app, controller_id, sessions_running=0)
    machine = await machine_of(app.factory, app.machine_id)
    assert controller_machine_idle(machine, timedelta(0), datetime.now(UTC))


async def test_a_machine_sleeps_only_once_every_workspace_is_idle(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=30)
    there = await join_workspace(app, "tenant-b", agents=1, member=True)
    reported = datetime.now(UTC) - timedelta(minutes=1)
    await update_machine(
        app.factory,
        app.machine_id,
        heartbeat=heartbeat_of(
            {app.workspace_id: (reported, 0), there.workspace_id: (reported, 2)}
        ),
    )
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("running", 1)
    await update_machine(
        app.factory,
        app.machine_id,
        heartbeat=heartbeat_of(
            {app.workspace_id: (reported, 0), there.workspace_id: (reported, 0)}
        ),
    )
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("stopped", 2)


async def test_a_machine_is_retained_only_once_no_workspace_has_an_agent(
    controller_app,
):
    app = controller_app
    await _idle_ready(app, minutes=30, agents=0)
    there = await join_workspace(app, "tenant-b", agents=1, member=True)
    reported = datetime.now(UTC) - timedelta(minutes=1)
    await update_machine(
        app.factory,
        app.machine_id,
        heartbeat=heartbeat_of(
            {app.workspace_id: (reported, 0), there.workspace_id: (reported, 0)}
        ),
    )
    [item] = await swept(app)
    # Workspace B still has an agent on it, so the machine sleeps on its disk.
    assert (item["desired_state"], item["revision"]) == ("stopped", 2)
    assert (await machine_of(app.factory, app.machine_id)).stop_reason == "idle"

    with tenant_scope(there.tenant_id):
        async with app.factory() as session:
            for definition in await session.scalars(
                select(AgentDefinition).where(
                    AgentDefinition.controller_id == there.controller_id
                )
            ):
                await session.delete(definition)
            await session.commit()
    before = datetime.now(UTC)
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("retained", 3)
    assert before + timedelta(days=7) <= datetime.fromisoformat(item["retain_until"])


async def test_controller_observation_fixture_is_accepted(controller_app):
    app = controller_app
    body = fixture("controller_observation.json")
    await update_machine(
        app.factory, app.machine_id, state="provisioning", revision=body["revision"]
    )
    item = await observe(app.client, app.machine_id, **body)
    assert set(item) == MACHINE_ITEM_KEYS
    assert item["state"] == "provisioning"
    assert item["data_volume_id"] == body["data_volume_id"]
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.instance_id == body["instance_id"]
    assert saved.instance_type == body["instance_type"]
    assert saved.running_observed_at is not None


async def test_an_eviction_count_is_logged_once_and_nothing_else_changes(
    controller_app, caplog
):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning", revision=1)
    with caplog.at_level("WARNING", logger="switch_core.gateway.hosted_controller"):
        plain = await observe(app.client, app.machine_id, state="running", revision=1)
        counted = await observe(
            app.client, app.machine_id, state="running", revision=1, evictions=2
        )
        zero = await observe(
            app.client, app.machine_id, state="running", revision=1, evictions=0
        )
    # The field changes nothing in what Core records or answers.
    assert plain == counted == zero
    lines = [r.getMessage() for r in caplog.records if "pushed off" in r.getMessage()]
    assert lines == [
        f"Cloud machine {app.machine_id}: its box was pushed off its machine 2 time(s) since the last observation."
    ]


async def test_an_eviction_is_remembered_as_visibility_v2s_box_moved(controller_app):
    """On this cluster a box only moves by eviction, so the count marks the box as moved for
    15 minutes (platform), and only a count above zero does."""
    from switch_core.visibility.recent_moves import recent_moves

    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning", revision=1)
    await observe(app.client, app.machine_id, state="running", revision=1, evictions=0)
    assert recent_moves.moved_at(app.machine_id, datetime.now(UTC)) is None
    await observe(app.client, app.machine_id, state="running", revision=1, evictions=1)
    moved = recent_moves.moved_at(app.machine_id, datetime.now(UTC))
    assert moved is not None and datetime.now(UTC) - moved < timedelta(minutes=1)


async def test_an_eviction_count_out_of_range_is_refused(controller_app):
    app = controller_app
    path = f"/hosted-controller/machines/{app.machine_id}/observation"
    for evictions in (-1, 1_000_001, 1.5, [1]):
        body = {"state": "running", "revision": 1, "evictions": evictions}
        response = await app.client.post(path, headers=HEADERS, json=body)
        assert response.status_code == 422


async def test_observation_rejects_unknown_fields_and_codes(controller_app):
    app = controller_app
    path = f"/hosted-controller/machines/{app.machine_id}/observation"
    for body in (
        {"state": "running", "revision": 1, "surprise": True},
        {"state": "error", "revision": 1, "error_code": "worker_needs_attention"},
        {"state": "sleeping", "revision": 1},
        {"state": "running", "revision": 0},
    ):
        response = await app.client.post(path, headers=HEADERS, json=body)
        assert response.status_code == 422
    missing = await app.client.post(
        f"/hosted-controller/machines/{uuid4()}/observation",
        headers=HEADERS,
        json={"state": "running", "revision": 1},
    )
    assert missing.status_code == 404


@pytest.mark.parametrize("desired", ["retained", "deleted"])
async def test_a_stop_report_never_moves_a_retained_or_deleted_desired_state(
    controller_app, desired
):
    """The box scaler scales a retained or deleted box to 0 and reports
    `stopping`, then `stopped`. Those reports set the observed state only:
    what Core wants for the machine, its retention and its stop reason stay
    exactly as they were."""
    app = controller_app
    retain_until = (
        datetime.now(UTC) + timedelta(days=7) if desired == "retained" else None
    )
    await update_machine(
        app.factory,
        app.machine_id,
        state="ready",
        desired_state=desired,
        stop_reason=None,
        retain_until=retain_until,
        revision=2,
    )
    for observed in ("stopping", "stopped"):
        item = await observe(app.client, app.machine_id, state=observed, revision=2)
        assert item["state"] == observed
        assert item["desired_state"] == desired
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.desired_state == desired
    assert saved.stop_reason is None
    assert saved.revision == 2
    assert (saved.retain_until is None) == (retain_until is None)


async def test_stale_observation_is_ignored_unless_it_carries_an_error(
    controller_app,
):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopping",
        desired_state="stopped",
        stop_reason="owner",
        revision=2,
    )
    ignored = await observe(
        app.client,
        app.machine_id,
        state="running",
        revision=1,
        data_volume_id="vol-stale",
    )
    assert ignored["state"] == "stopping"
    assert ignored["desired_state"] == "stopped"
    assert ignored["data_volume_id"] is None
    ahead = await observe(app.client, app.machine_id, state="stopped", revision=3)
    assert ahead["state"] == "stopping"
    recorded = await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance could not be stopped.",
        error_code="machine_needs_attention",
    )
    assert recorded["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error == "The instance could not be stopped."
    assert saved.error_code == "machine_needs_attention"


async def test_an_observation_ahead_of_core_is_ignored_even_with_an_error(
    controller_app,
):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="ready", revision=2)
    item = await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=3,
        error="The instance failed its status checks.",
    )
    assert item["state"] == "ready"
    assert (await machine_of(app.factory, app.machine_id)).error is None


@pytest.mark.parametrize("state", ["queued", "provisioning"])
async def test_stale_error_does_not_overwrite_a_newer_retry(controller_app, state):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state=state, revision=2)
    item = await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
    )
    assert item["state"] == state
    saved = await machine_of(app.factory, app.machine_id)
    assert (saved.state, saved.error, saved.error_code) == (state, None, None)


async def test_stale_error_is_recorded_on_a_ready_machine(controller_app):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="ready", revision=2)
    item = await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance failed its status checks.",
    )
    assert item["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error == "The instance failed its status checks."


async def test_running_observation_waits_for_a_status_report(controller_app):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=0)
    await update_machine(app.factory, app.machine_id, state="provisioning")
    first = await observe(app.client, app.machine_id, state="running", revision=1)
    assert first["state"] == "provisioning"
    observed = (await machine_of(app.factory, app.machine_id)).running_observed_at
    assert observed is not None
    again = await observe(app.client, app.machine_id, state="running", revision=1)
    assert again["state"] == "provisioning"
    assert (
        await machine_of(app.factory, app.machine_id)
    ).running_observed_at == observed
    await report_status(app, controller_id, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "ready"
    for state in ("running", "provisioning"):
        item = await observe(app.client, app.machine_id, state=state, revision=1)
        assert item["state"] == "ready"


async def test_a_status_report_does_not_ready_a_machine_being_stopped(
    controller_app,
):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=0)
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        desired_state="stopped",
        stop_reason="owner",
        running_observed_at=datetime.now(UTC),
    )
    await report_status(app, controller_id, sessions_running=0)
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.state == "provisioning"
    assert saved.heartbeat_at is not None


@pytest.mark.parametrize(
    "state", ["stopping", "stopped", "deleting", "deleted", "retained"]
)
async def test_lifecycle_observations_are_copied(controller_app, state):
    app = controller_app
    await update_machine(
        app.factory, app.machine_id, state="ready", error_code="disk_full"
    )
    item = await observe(app.client, app.machine_id, state=state, revision=1)
    assert item["state"] == state
    assert (await machine_of(app.factory, app.machine_id)).error_code is None


async def test_a_deleted_machine_leaves_the_listing_and_ignores_observations(
    controller_app,
):
    app = controller_app
    await observe(app.client, app.machine_id, state="deleted", revision=1)
    assert await list_machines(app.client) == []
    item = await observe(app.client, app.machine_id, state="running", revision=1)
    assert item["state"] == "deleted"


async def test_error_observation_is_kept_until_retry(controller_app):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning")
    errored = await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
    )
    assert errored["state"] == "error"
    for state in ("running", "provisioning", "stopped"):
        item = await observe(app.client, app.machine_id, state=state, revision=1)
        assert item["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.error == "The instance failed its status checks."
    assert saved.error_code == "machine_needs_attention"
    defaulted = await observe(app.client, app.machine_id, state="error", revision=1)
    assert defaulted["state"] == "error"
    saved = await machine_of(app.factory, app.machine_id)
    assert "Retry" in saved.error
    assert saved.error_code is None


async def _errored_retained(app: ControllerApp, retain_until: datetime) -> None:
    await update_machine(
        app.factory,
        app.machine_id,
        state="error",
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
        desired_state="retained",
        retain_until=retain_until,
        revision=2,
    )


@pytest.mark.parametrize("state", ["retained", "deleting", "deleted"])
async def test_retiring_an_errored_machine_replaces_its_error(controller_app, state):
    app = controller_app
    await _errored_retained(app, datetime.now(UTC) + timedelta(days=7))
    item = await observe(app.client, app.machine_id, state=state, revision=2)
    assert item["state"] == state
    saved = await machine_of(app.factory, app.machine_id)
    assert (saved.error, saved.error_code) == (None, None)


async def test_errored_machine_retained_after_its_last_agent_expires(controller_app):
    app = controller_app
    await _errored_retained(app, datetime.now(UTC) - timedelta(seconds=1))
    await observe(app.client, app.machine_id, state="retained", revision=2)
    [item] = await swept(app)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "retained",
        "deleted",
        3,
    )


async def test_retention_sweep_deletes_an_expired_errored_machine(controller_app):
    app = controller_app
    await _errored_retained(app, datetime.now(UTC) - timedelta(seconds=1))
    [item] = await swept(app)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "deleted",
        3,
    )
    item = await observe(app.client, app.machine_id, state="deleting", revision=3)
    assert item["state"] == "deleting"
    saved = await machine_of(app.factory, app.machine_id)
    assert (saved.error, saved.error_code) == (None, None)


async def test_retention_sweep_keeps_an_errored_machine_inside_its_window(
    controller_app,
):
    app = controller_app
    until = datetime.now(UTC) + timedelta(days=3)
    await _errored_retained(app, until)
    [item] = await list_machines(app.client)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "retained",
        2,
    )
    assert item["retain_until"] == until.isoformat()


def heartbeat_of(reports: dict[str, tuple[datetime, int | None]]) -> dict:
    """A heartbeat with, per workspace row on the machine, when its controller
    last reported and how many sessions it said ran."""
    return {
        "disk": None,
        "memory": None,
        "controllers": {
            key: {"at": at.isoformat(), "sessions_running": sessions}
            for key, (at, sessions) in reports.items()
        },
    }


async def _idle_ready(
    app: ControllerApp,
    *,
    minutes: int,
    agents: int = 1,
    sessions: int | None = 0,
    reported: timedelta = timedelta(minutes=1),
) -> str:
    """A ready machine whose controller, with `agents` placed on it, last
    reported `reported` ago that `sessions` run, and which went quiet 31
    minutes ago. The controller id."""
    app.config.hosted_idle_stop_minutes = minutes
    controller_id, _ = await enrolled(app, agents=agents)
    now = datetime.now(UTC)
    await update_machine(
        app.factory,
        app.machine_id,
        state="ready",
        active_at=now - timedelta(minutes=31),
        heartbeat=heartbeat_of({app.workspace_id: (now - reported, sessions)}),
        heartbeat_at=now - reported,
        running_observed_at=now - timedelta(hours=1),
    )
    return controller_id


async def test_idle_machine_sleeps_once_its_controller_reports_it_idle(
    controller_app,
):
    app = controller_app
    await _idle_ready(app, minutes=30)
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("stopped", 2)
    saved = await machine_of(app.factory, app.machine_id)
    assert saved.stop_reason == "idle"
    assert saved.running_observed_at is None
    assert saved.retain_until is None


async def test_recent_machine_activity_keeps_it_awake(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=30)
    await update_machine(
        app.factory,
        app.machine_id,
        active_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("running", 1)


async def test_running_sessions_keep_it_awake(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=30, sessions=2)
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "running"


async def test_a_report_of_running_sessions_renews_its_activity(controller_app):
    app = controller_app
    controller_id = await _idle_ready(app, minutes=30)
    before = datetime.now(UTC)
    await report_status(app, controller_id, sessions_running=1)
    await report_status(app, controller_id, sessions_running=0)
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "running"
    assert (await machine_of(app.factory, app.machine_id)).active_at >= before


@pytest.mark.parametrize(
    ("sessions", "reported"),
    [(0, timedelta(minutes=10)), (None, timedelta(minutes=1))],
    ids=["stopped-reporting", "no-session-count"],
)
async def test_a_machine_not_known_to_be_idle_is_kept_awake(
    controller_app, sessions, reported
):
    app = controller_app
    await _idle_ready(app, minutes=30, sessions=sessions, reported=reported)
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "running"


async def test_a_suspended_owners_machine_is_put_to_sleep_not_replaced(controller_app):
    """Its controllers are refused, so they stop reporting: that is neither
    idle nor a broken machine, and it sleeps rather than running on."""
    app = controller_app
    await _idle_ready(app, minutes=30, reported=timedelta(minutes=10))
    await update_machine(
        app.factory, app.machine_id, active_at=datetime.now(UTC) - timedelta(minutes=1)
    )
    owner_id = (await machine_of(app.factory, app.machine_id)).owner_id
    async with app.factory() as session:
        owner = await session.get(User, owner_id)
        assert owner is not None
        owner.suspended_at = datetime.now(UTC)
        owner.suspended_by_role = "operator"
        await session.commit()

    [item] = await swept(app)

    assert (item["desired_state"], item["revision"]) == ("stopped", 2)
    saved = await machine_of(app.factory, app.machine_id)
    assert (saved.state, saved.stop_reason) == ("ready", "idle")


async def test_idle_stop_is_off_when_the_setting_is_zero(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=0)
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("running", 1)


async def test_only_a_ready_running_machine_is_put_to_sleep(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=30)
    await update_machine(app.factory, app.machine_id, state="provisioning")
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "running"


async def test_idle_machine_whose_agents_were_removed_keeps_its_disk(controller_app):
    app = controller_app
    await _idle_ready(app, minutes=30, agents=0)
    before = datetime.now(UTC)
    [item] = await swept(app)
    assert (item["desired_state"], item["revision"]) == ("retained", 2)
    retain_until = datetime.fromisoformat(item["retain_until"])
    assert before + timedelta(days=7) <= retain_until
    assert retain_until <= datetime.now(UTC) + timedelta(days=7)


@pytest.mark.parametrize(
    ("agents", "reason"), [(1, "idle"), (0, "retained")], ids=["stopped", "released"]
)
async def test_an_idle_machine_going_quiet_is_counted_either_way(
    controller_app, machine_metrics, agents, reason
):
    """Idle with agents, it's stopped; idle with none, it's released with its
    disk kept. Both are the machine going quiet, counted apart by reason."""
    app = controller_app
    await _idle_ready(app, minutes=30, agents=agents)
    await swept(app)
    stopped = [
        dict(point.attributes)["reason"]
        for payload in machine_metrics.collect()
        if payload.name == "switch.hosted.machine_events"
        for point in payload.numbers
        if dict(point.attributes)["event"] == "stopped"
    ]
    assert stopped == [reason]


@pytest.mark.parametrize(
    ("agents", "reason"), [(1, "idle"), (0, "retained")], ids=["stopped", "released"]
)
async def test_an_idle_box_going_quiet_is_counted_as_a_box(
    controller_app, machine_metrics, agents, reason
):
    """A box stopped or released when idle counts under
    `backend:box`, whichever way it goes quiet."""
    app = controller_app
    await _idle_ready(app, minutes=30, agents=agents)
    await update_machine(app.factory, app.machine_id, backend="box")
    await swept(app)
    stopped = [
        dict(point.attributes)
        for payload in machine_metrics.collect()
        if payload.name == "switch.hosted.machine_events"
        for point in payload.numbers
        if dict(point.attributes)["event"] == "stopped"
    ]
    assert stopped == [{"event": "stopped", "reason": reason, "backend": "box"}]


async def test_a_machine_asleep_with_agents_stays_asleep(controller_app):
    app = controller_app
    await enrolled(app, agents=1)
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        revision=2,
    )
    [item] = await list_machines(app.client)
    assert (item["desired_state"], item["revision"]) == ("stopped", 2)


async def _empty_machine(app: ControllerApp, **values) -> tuple[str, str]:
    """Another owner's machine whose controller never enrolled, quiet for 31 minutes."""
    async with app.factory() as session:
        owner = User(
            name="empty", email="empty@example.com", role="user", password_hash="x"
        )
        session.add(owner)
        await session.flush()
        machine = await seed_machine(
            session,
            owner_id=owner.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
        )
        workspace = await workspace_on(session, machine.id)
        assert workspace is not None
        machine.active_at = datetime.now(UTC) - timedelta(minutes=31)
        machine.heartbeat = heartbeat_of({workspace.id: (datetime.now(UTC), 0)})
        machine.heartbeat_at = datetime.now(UTC)
        for key, value in values.items():
            setattr(machine, key, value)
        await session.commit()
        return machine.id, owner.id


@pytest.mark.parametrize(
    ("minutes", "values"),
    [
        (30, {}),
        (0, {"state": "stopped", "desired_state": "stopped", "stop_reason": "idle"}),
    ],
    ids=["idle", "idle-sleeping"],
)
async def test_machine_that_never_hosted_an_agent_is_released(
    controller_app, minutes, values
):
    app = controller_app
    app.config.hosted_idle_stop_minutes = minutes
    machine_id, _ = await _empty_machine(app, **values)
    before = datetime.now(UTC)
    item = await swept_one(app, machine_id)
    assert (item["desired_state"], item["revision"]) == ("retained", 2)
    assert before <= datetime.fromisoformat(item["retain_until"]) <= datetime.now(UTC)
    await observe(app.client, machine_id, state="retained", revision=2)
    assert (await swept_one(app, machine_id))["desired_state"] == "deleted"


async def test_owner_stopped_empty_machine_is_left_alone(controller_app):
    app = controller_app
    machine_id, _ = await _empty_machine(
        app, state="stopped", desired_state="stopped", stop_reason="owner"
    )
    item = await listed(app.client, machine_id)
    assert (item["desired_state"], item["revision"]) == ("stopped", 1)


async def test_errored_machine_that_never_hosted_an_agent_is_released(controller_app):
    """Released 30 minutes after it failed (`ERRORED_UNCLAIMED_AFTER`), not
    after the idle window, which is longer."""
    app = controller_app
    app.config.hosted_idle_stop_minutes = 120
    machine_id, _ = await _empty_machine(
        app,
        state="error",
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
        updated_at=datetime.now(UTC) - timedelta(minutes=31),
    )
    before = datetime.now(UTC)
    item = await swept_one(app, machine_id)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "retained",
        2,
    )
    assert before <= datetime.fromisoformat(item["retain_until"]) <= datetime.now(UTC)
    await observe(app.client, machine_id, state="retained", revision=2)
    item = await swept_one(app, machine_id)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "retained",
        "deleted",
        3,
    )


async def test_errored_machine_that_enrolled_is_left_for_its_owner(controller_app):
    app = controller_app
    app.config.hosted_idle_stop_minutes = 120
    await enrolled(app, agents=0)
    await update_machine(
        app.factory,
        app.machine_id,
        state="error",
        error="The instance failed its status checks.",
        updated_at=datetime.now(UTC) - timedelta(minutes=31),
    )
    [item] = await swept(app)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "running",
        1,
    )


async def test_recently_errored_empty_machine_is_left_alone(controller_app):
    app = controller_app
    app.config.hosted_idle_stop_minutes = 120
    machine_id, _ = await _empty_machine(
        app,
        state="error",
        error="The instance failed its status checks.",
        updated_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    item = await swept_one(app, machine_id)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "running",
        1,
    )


async def test_errored_machine_is_never_released_with_idle_stops_off(controller_app):
    app = controller_app
    app.config.hosted_idle_stop_minutes = 0
    machine_id, _ = await _empty_machine(
        app,
        state="error",
        error="The instance failed its status checks.",
        updated_at=datetime.now(UTC) - timedelta(minutes=31),
    )
    item = await swept_one(app, machine_id)
    assert (item["state"], item["desired_state"], item["revision"]) == (
        "error",
        "running",
        1,
    )


async def _claim(factory, owner_id: str) -> CloudMachine:
    async with factory() as session:
        await lock_claims(session)
        claimed = await CloudMachineStore().claim(
            session,
            factory,
            owner_id=owner_id,
            capacity=2,
            now=datetime.now(UTC),
            revoke=no_revoke,
            per_workspace=0,
            per_person=0,
            pool_pick=None,
        )
        machine = claimed.machine
        await session.commit()
        return machine


async def test_a_released_machine_is_revived_by_a_claim(controller_app):
    app = controller_app
    app.config.hosted_idle_stop_minutes = 30
    machine_id, owner_id = await _empty_machine(app)
    assert (await swept_one(app, machine_id))["desired_state"] == "retained"
    revived = await _claim(app.factory, owner_id)
    assert (revived.id, revived.desired_state, revived.retain_until) == (
        machine_id,
        "running",
        None,
    )
    await update_machine(
        app.factory, machine_id, state="deleted", desired_state="deleted"
    )
    # Deleted, it comes back with its id, as a box (one machine id for life).
    replaced = await _claim(app.factory, owner_id)
    assert (replaced.id, replaced.backend) == (machine_id, "box")
    assert replaced.desired_state == "running"


async def test_a_workspace_its_owner_left_no_longer_keeps_the_machine_awake(
    controller_app,
):
    app = controller_app
    here, _ = await enrolled(app, agents=0)
    left = await join_workspace(app, "tenant-b", agents=0, member=True)
    await report_status(app, here, sessions_running=0)
    with tenant_scope(left.tenant_id):
        await report_status(app, left.controller_id, sessions_running=0)
        async with app.factory() as session:
            await session.delete(
                await session.get(TenantMember, (left.tenant_id, app.owner_id))
            )
            await session.commit()
    assert set(controller_reports(await machine_of(app.factory, app.machine_id))) == {
        app.workspace_id,
        left.workspace_id,
    }
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 200, response.text
    machine = await machine_of(app.factory, app.machine_id)
    assert set(controller_reports(machine)) == {app.workspace_id}


async def test_a_revoked_workspace_controller_enrolls_again_and_the_others_keep_theirs(
    controller_app,
):
    app = controller_app
    here, _ = await enrolled(app, agents=1)
    there = await join_workspace(app, "tenant-b", agents=1, member=True)
    before = (await machine_of(app.factory, app.machine_id)).revision
    with tenant_scope(there.tenant_id):
        async with app.factory() as session:
            controller = await session.get(AgentController, there.controller_id)
            assert controller is not None
            controller.revoked_at = datetime.now(UTC)
            machine = await enroll_revoked_again(
                session, there.controller_id, datetime.now(UTC)
            )
            await session.commit()
    assert machine is not None and machine.revision == before + 1
    response = await prepare(app.client, app.machine_id)
    assert response.status_code == 200, response.text
    by_key = {entry["key"]: entry for entry in response.json()["controllers"]}
    assert (
        by_key[app.workspace_id]["id"],
        by_key[app.workspace_id]["enrollment_code"],
    ) == (
        here,
        None,
    )
    assert by_key[there.workspace_id]["id"] is None
    assert by_key[there.workspace_id]["enrollment_code"] is not None


async def test_a_stopped_machine_enrolls_its_revoked_controller_at_its_next_start(
    controller_app,
):
    app = controller_app
    here, _ = await enrolled(app, agents=0)
    await update_machine(
        app.factory, app.machine_id, desired_state="stopped", stop_reason="owner"
    )
    before = (await machine_of(app.factory, app.machine_id)).revision
    async with app.factory() as session:
        assert await enroll_revoked_again(session, here, datetime.now(UTC)) is not None
        await session.commit()
    assert (await machine_of(app.factory, app.machine_id)).revision == before


async def test_the_operator_s_machine_list_says_when_machines_are_open_to_all(
    controller_app,
):
    app = controller_app
    fastapi_app = app.client._transport.app
    listed = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert "open_to_all" not in listed.json()  # the fixture lists its workspace
    # Unset lists admit nobody with a box cluster: not open to all.
    fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
        update={"allowed_tenant_ids": None, "allowed_user_ids": None}
    )
    listed = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert "open_to_all" not in listed.json()
    fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
        update={"allowed_tenant_ids": ["*"], "allowed_user_ids": ["*"]}
    )
    listed = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert listed.json()["open_to_all"] is True
    # The owner's own view never carries how the server is configured.
    owned = await app.client.get("/hosted-machines")
    assert owned.status_code == 200
    assert "open_to_all" not in owned.json()
    fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
        update={"allowed_tenant_ids": ["*"], "allowed_user_ids": [app.owner_id]}
    )
    listed = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert "open_to_all" not in listed.json()


# ── The box-cluster switch: without a box cluster, v1 as before boxes ─────────────


async def test_with_a_box_cluster_a_retained_box_is_left_retained(controller_app):
    """With a box cluster, the listing never touches a retained box's retention:
    it stays `retained`, with its `retain_until`, as before the switch."""
    app = controller_app
    until = datetime.now(UTC) + timedelta(days=7)
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="ready",
        desired_state="retained",
        stop_reason=None,
        retain_until=until,
    )
    await listed(app.client, app.machine_id)
    machine = await machine_of(app.factory, app.machine_id)
    assert (machine.desired_state, machine.stop_reason) == ("retained", None)
    assert machine.retain_until == until


async def test_without_a_box_cluster_a_box_marked_for_deletion_is_left_as_it_is(
    controller_app, box_cluster_off
):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="ready",
        desired_state="deleted",
    )
    await listed(app.client, app.machine_id)
    machine = await machine_of(app.factory, app.machine_id)
    assert machine.desired_state == "deleted"


async def test_without_a_box_cluster_leaves_a_v1_machine_running(
    controller_app, box_cluster_off
):
    app = controller_app
    await update_machine(
        app.factory, app.machine_id, state="ready", desired_state="running"
    )
    await listed(app.client, app.machine_id)
    machine = await machine_of(app.factory, app.machine_id)
    assert machine.backend == "vm" and machine.desired_state == "running"


async def test_without_a_box_cluster_a_v1_code_is_reused_as_before(
    controller_app, box_cluster_off
):
    """Before v2, the stored code for a revision was handed out as
    it was; without a box cluster, still so, and nothing is retired."""
    app = controller_app
    first = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    app.enrollment.dead.add(first["enrollment_code"])
    again = (await prepare(app.client, app.machine_id)).json()["controllers"][0]
    assert again["enrollment_code"] == first["enrollment_code"]
    assert app.enrollment.retired == []


async def test_without_a_box_cluster_the_listing_is_as_before_boxes(
    controller_app, box_cluster_off
):
    """Production today: a v1 machine's row carries no `backend`, and the list
    never says it's open to all, whatever the lists say."""
    app = controller_app
    fastapi_app = app.client._transport.app
    for lists in (
        {"allowed_tenant_ids": None, "allowed_user_ids": None},
        {"allowed_tenant_ids": ["*"], "allowed_user_ids": ["*"]},
    ):
        fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
            update=lists
        )
        body = (
            await app.client.get("/hosted-controller/machines", headers=HEADERS)
        ).json()
        assert "open_to_all" not in body
        (row,) = [m for m in body["machines"] if m["machine_id"] == app.machine_id]
        assert "backend" not in row and "box_expected" not in row


async def test_without_a_box_cluster_the_owners_summary_is_as_before_boxes(
    controller_app, box_cluster_off
):
    app = controller_app
    owned = await app.client.get("/hosted-machines")
    assert owned.status_code == 200, owned.text
    (machine,) = owned.json()["machines"]
    for key in ("backend", "start", "room", "awake"):
        assert key not in machine


async def test_without_a_box_cluster_a_wrong_token_is_refused_but_never_locked_out(
    controller_app, box_cluster_off, monkeypatch
):
    """As before boxes: every wrong token gets a 401, counted, with no WARN and
    no lockout, however many come from one address."""
    from switch_core.bridges.agent import refusals

    monkeypatch.setattr(refusals, "_DEFAULT", None)
    app = controller_app
    wrong = {"Authorization": "Bearer " + "w" * 40}
    for _ in range(refusals.LOCKOUT_AFTER + 5):
        refused = await app.client.get("/hosted-controller/machines", headers=wrong)
        assert refused.status_code == 401
    ok = await app.client.get("/hosted-controller/machines", headers=HEADERS)
    assert ok.status_code == 200
    assert refusals._DEFAULT is None  # the guard was never touched


async def test_with_a_box_cluster_the_owners_summary_names_the_backend(controller_app):
    """Console tells a v2 box by it (`backend`), not by guessing."""
    app = controller_app
    owned = await app.client.get("/hosted-machines")
    assert owned.status_code == 200, owned.text
    (machine,) = owned.json()["machines"]
    assert machine["backend"] == "vm"
    await update_machine(app.factory, app.machine_id, backend="box")
    (machine,) = (await app.client.get("/hosted-machines")).json()["machines"]
    assert machine["backend"] == "box"


@pytest.fixture
def reported(monkeypatch):
    """What the operator controller's routes report."""
    service, sink = recording_telemetry()
    monkeypatch.setattr(hosted_controller, "current_telemetry", lambda: service)
    return sink


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"updated_at_minutes_ago": 11}, "not_scheduled"),
        (
            {"state": "provisioning", "running_observed_at_minutes_ago": 11},
            "never_connected",
        ),
        ({"state": "provisioning", "updated_at_minutes_ago": 11}, "never_started"),
    ],
)
async def test_each_timeout_is_reported_with_its_own_reason(
    controller_app, reported, values, reason
):
    app = controller_app
    now = datetime.now(UTC)
    changes: dict[str, object] = {}
    if "state" in values:
        changes["state"] = values["state"]
    if "updated_at_minutes_ago" in values:
        changes["updated_at"] = now - timedelta(
            minutes=values["updated_at_minutes_ago"]
        )
    if "running_observed_at_minutes_ago" in values:
        changes["running_observed_at"] = now - timedelta(
            minutes=values["running_observed_at_minutes_ago"]
        )
    await update_machine(app.factory, app.machine_id, **changes)

    await swept(app)
    await swept(app)

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": reason}
    ]


async def test_a_departed_owner_is_reported_once(controller_app, reported):
    app = controller_app
    async with app.factory() as session:
        await session.delete(
            await session.get(TenantMember, (require_tenant_id(), app.owner_id))
        )
        await session.commit()

    assert (await prepare(app.client, app.machine_id)).status_code == 409
    assert (await prepare(app.client, app.machine_id)).status_code == 409

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "owner_left"}
    ]


async def test_an_observed_error_is_reported_by_its_code_once(controller_app, reported):
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning")
    for _ in range(2):
        await observe(
            app.client,
            app.machine_id,
            state="error",
            revision=1,
            error="The instance failed its status checks.",
            error_code="machine_needs_attention",
        )

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "needs_attention"}
    ]


@pytest.fixture
def machine_metrics():
    """An installed metrics registry, as with OTLP configured."""
    from switch_core.observability.metrics import MetricsRegistry, install, uninstall

    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


def _failure_reasons(registry) -> list[str]:
    return sorted(
        dict(point.attributes)["reason"]
        for payload in registry.collect()
        if payload.name == "switch.hosted.machine_events"
        for point in payload.numbers
        if dict(point.attributes)["event"] == "failed"
    )


@pytest.mark.parametrize(
    ("revision", "reported_hours_ago", "reason"),
    [
        (1, None, "never_connected"),
        # A retry after a failed first launch moves the revision on, but the
        # machine has still never run.
        (3, None, "never_connected"),
        (3, 2, "wake_failed"),
    ],
)
async def test_a_machine_that_was_woken_and_never_connected_counts_as_wake_failed(
    controller_app,
    reported,
    machine_metrics,
    caplog,
    revision,
    reported_hours_ago,
    reason,
):
    """A machine that has reported before and then misses its connect
    deadline (a wake or a restart that didn't come back) counts as
    `wake_failed` on the hosted metric and log line. One that never reported
    is a first launch, retried or not. Product telemetry keeps its
    `never_connected`."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        revision=revision,
        running_observed_at=datetime.now(UTC) - timedelta(minutes=11),
        heartbeat_at=(
            None
            if reported_hours_ago is None
            else datetime.now(UTC) - timedelta(hours=reported_hours_ago)
        ),
    )
    caplog.set_level(logging.WARNING, logger="switch_core.gateway.hosted_controller")
    await swept(app)

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "never_connected"}
    ]
    assert _failure_reasons(machine_metrics) == [reason]
    (line,) = [r for r in caplog.records if "failed:" in r.getMessage()]
    fields = getattr(line, STRUCTURED_FIELDS)["switch"]
    assert fields == {
        "event": "hosted.machine_failed",
        "reason": reason,
        "machine": app.machine_id,
    }
    assert "event.name" not in json.dumps(getattr(line, STRUCTURED_FIELDS))


@pytest.mark.parametrize(
    ("desired_state", "reason"),
    [
        ("stopped", "stop_failed"),
        ("retained", "stop_failed"),
        ("deleted", "stop_failed"),
        ("running", "reported"),
    ],
)
async def test_an_error_while_stopping_counts_as_stop_failed(
    controller_app, reported, machine_metrics, desired_state, reason
):
    """An error observed while the machine is wanted stopped, retained or
    deleted counts as `stop_failed` on the hosted metric; while it's wanted
    running, as the report it is. Product telemetry keeps its reason."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopping",
        desired_state=desired_state,
        stop_reason="owner" if desired_state == "stopped" else None,
    )
    await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance would not stop.",
    )

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "reported"}
    ]
    assert _failure_reasons(machine_metrics) == [reason]


@pytest.mark.parametrize(
    ("first_ready_hours_ago", "state", "observed_revision", "reason"),
    [
        # Never ready: the launch was refused or never came up.
        (None, "provisioning", 2, "launch_refused"),
        # Ready before: a machine that needs attention later isn't a launch.
        (2, "provisioning", 2, "needs_attention"),
        # A late report from an earlier revision, on a machine that is ready.
        (2, "ready", 1, "needs_attention"),
        # A late report from an earlier revision on one never ready: stopped
        # before its first launch came up, then asked to run again. (A late
        # report while it's queued or provisioning is ignored by design.)
        (None, "stopped", 1, "launch_refused"),
    ],
)
async def test_needing_attention_before_ever_being_ready_counts_as_launch_refused(
    controller_app,
    reported,
    machine_metrics,
    first_ready_hours_ago,
    state,
    observed_revision,
    reason,
):
    """A machine that reports it needs attention and has never been ready (a
    launch the controller refused, a box that never got ready) counts as
    `launch_refused` on the hosted metric, which "launches failing" counts. One
    that has been ready keeps `needs_attention`, which it doesn't. Product
    telemetry keeps its `needs_attention` either way."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state=state,
        revision=2,
        first_ready_at=(
            None
            if first_ready_hours_ago is None
            else datetime.now(UTC) - timedelta(hours=first_ready_hours_ago)
        ),
    )
    await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=observed_revision,
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
    )

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "needs_attention"}
    ]
    assert _failure_reasons(machine_metrics) == [reason]


@pytest.mark.parametrize(
    ("desired_state", "first_ready", "reason", "finer"),
    [
        ("running", False, "needs_attention", "launch_refused"),
        ("running", True, "needs_attention", None),
        ("running", False, "reported", None),
        ("deleted", False, "needs_attention", "stop_failed"),
        ("stopped", True, "reported", "stop_failed"),
    ],
)
def test_the_finer_failure_word(desired_state, first_ready, reason, finer) -> None:
    """The rule on its own, without a database."""
    from types import SimpleNamespace

    from switch_core.gateway.hosted_controller import _observed_finer

    machine = SimpleNamespace(
        desired_state=desired_state,
        first_ready_at=datetime.now(UTC) if first_ready else None,
    )
    assert _observed_finer(machine, reason) == finer  # type: ignore[arg-type]


async def test_a_late_report_on_a_never_ready_machine_wanted_stopped_is_stop_failed(
    controller_app, reported, machine_metrics
):
    """The wanted-down twin of the late-report case above: never ready, still
    wanted stopped, an earlier revision's error counts as `stop_failed`."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="owner",
        revision=2,
        first_ready_at=None,
    )
    await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance failed its status checks.",
        error_code="machine_needs_attention",
    )

    assert reported.events("cloud_machine_failed") == [
        {"backend": "vm", "reason": "needs_attention"}
    ]
    assert _failure_reasons(machine_metrics) == ["stop_failed"]


async def test_an_error_while_stopping_stays_stop_failed_before_ever_being_ready(
    controller_app, reported, machine_metrics
):
    """Wanted down, an error is `stop_failed` even on a machine never ready."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopping",
        desired_state="deleted",
        first_ready_at=None,
    )
    await observe(
        app.client,
        app.machine_id,
        state="error",
        revision=1,
        error="The instance would not stop.",
        error_code="machine_needs_attention",
    )

    assert _failure_reasons(machine_metrics) == ["stop_failed"]


@pytest.mark.parametrize(
    ("extra", "accepted"),
    [
        ({"cloud_errors": [{"call": "launch", "kind": "capacity", "count": 2}]}, True),
        ({"cloud_errors": []}, True),
        ({"reconciler_errors": {"cloud": 3, "core_api": 0}}, True),
        (
            {
                "cloud_errors": [
                    {"call": "launch", "kind": "capacity", "count": 1, "code": "X"}
                ]
            },
            False,
        ),
        (
            {
                "cloud_errors": [
                    {"call": "RunInstances", "kind": "capacity", "count": 1}
                ]
            },
            False,
        ),
        ({"cloud_errors": [{"call": "launch", "kind": "capacity", "count": 0}]}, False),
        (
            {"cloud_errors": [{"call": "launch", "kind": "capacity", "count": 10**7}]},
            False,
        ),
        (
            {"cloud_errors": [{"call": "launch", "kind": "capacity", "count": 1}] * 29},
            False,
        ),
        ({"reconciler_errors": {"cloud": -1}}, False),
        ({"reconciler_errors": {"cloud": 10**7}}, False),
        ({"reconciler_errors": {"free text": 1}}, False),
    ],
)
async def test_the_reconcilers_error_fields_are_strict_and_never_stored(
    controller_app, extra, accepted
):
    """The reconciler's error fields have strict types: a value outside them
    is refused. They're counted (below), never stored on the machine."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning")
    before = await machine_of(app.factory, app.machine_id)
    response = await app.client.post(
        f"/hosted-controller/machines/{app.machine_id}/observation",
        headers=HEADERS,
        json={"state": "provisioning", "revision": 1, **extra},
    )
    assert (response.status_code == 200) is accepted, response.text
    after = await machine_of(app.factory, app.machine_id)
    assert (after.state, after.error, after.heartbeat) == (
        before.state,
        before.error,
        before.heartbeat,
    )


def _counted(registry, name: str) -> dict[tuple[tuple[str, str], ...], float]:
    return {
        tuple(sorted(dict(point.attributes).items())): point.value
        for payload in registry.collect()
        if payload.name == name
        for point in payload.numbers
    }


async def test_the_reconcilers_errors_are_counted_from_the_shared_fixture(
    controller_app, machine_metrics
):
    """The observation the reconciler sends (the same fixture its
    own tests build) counts its cloud error by call and kind, and its own
    errors by kind."""
    app = controller_app
    body = fixture("controller_observation_with_errors.json")
    await update_machine(
        app.factory, app.machine_id, state="provisioning", revision=body["revision"]
    )
    await observe(app.client, app.machine_id, **body)
    collected = list(machine_metrics.collect())

    def points(name: str) -> dict:
        return {
            tuple(sorted(dict(point.attributes).items())): point.value
            for payload in collected
            if payload.name == name
            for point in payload.numbers
        }

    assert points("switch.hosted.cloud_errors") == {
        (("backend", "vm"), ("call", "describe"), ("kind", "throttled")): 1.0,
        (("backend", "vm"), ("call", "launch"), ("kind", "capacity")): 1.0,
    }
    assert points("switch.hosted.controller_errors") == {
        (("kind", "cloud"),): 2.0,
        (("kind", "core_api"),): 1.0,
    }
    saved = await machine_of(app.factory, app.machine_id)
    assert "cloud_errors" not in (saved.heartbeat or {})


async def test_a_stale_observation_still_counts_its_errors(
    controller_app, machine_metrics
):
    """Core answers 200 to an observation for an old revision, so the
    reconciler forgets what it sent: those errors count too, once."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning", revision=3)
    await observe(
        app.client,
        app.machine_id,
        state="provisioning",
        revision=2,
        cloud_errors=[{"call": "stop", "kind": "throttled", "count": 3}],
    )
    assert _counted(machine_metrics, "switch.hosted.cloud_errors") == {
        (("backend", "vm"), ("call", "stop"), ("kind", "throttled")): 3.0
    }


@pytest.mark.parametrize(
    ("state", "observed"), [("deleted", "running"), ("error", "provisioning")]
)
async def test_an_observation_core_ignores_still_counts_its_errors(
    controller_app, machine_metrics, state, observed
):
    """Core answers 200 and changes nothing for a deleted machine, or one in
    error that the observation can't replace. The reconciler forgets what it
    sent, so the answer still commits, and the errors count once."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, state=state)
    await observe(
        app.client,
        app.machine_id,
        state=observed,
        revision=1,
        reconciler_errors={"cloud": 2},
    )
    assert _counted(machine_metrics, "switch.hosted.controller_errors") == {
        (("kind", "cloud"),): 2.0
    }


async def test_an_observation_that_fails_before_its_commit_counts_nothing(
    controller_app, machine_metrics, monkeypatch
):
    """The answer isn't a 200, so the reconciler keeps the batch and sends it
    again: counting it here as well would count it twice."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, state="provisioning")

    def broken(*_args, **_kwargs):
        raise RuntimeError("fails before the commit")

    monkeypatch.setattr(hosted_controller, "_report_failure", broken)
    try:
        response = await app.client.post(
            f"/hosted-controller/machines/{app.machine_id}/observation",
            headers=HEADERS,
            json={"state": "error", "revision": 1, "reconciler_errors": {"cloud": 2}},
        )
    except RuntimeError:
        pass
    else:
        assert response.status_code >= 500
    assert _counted(machine_metrics, "switch.hosted.controller_errors") == {}


async def test_errors_for_an_unknown_machine_are_not_counted(
    controller_app, machine_metrics
):
    """Refused with a 404, so the reconciler keeps them and sends them again:
    counting them here would count them twice."""
    response = await controller_app.client.post(
        "/hosted-controller/machines/00000000-0000-4000-8000-00000000dead/observation",
        headers=HEADERS,
        json={
            "state": "provisioning",
            "revision": 1,
            "reconciler_errors": {"cloud": 4},
        },
    )
    assert response.status_code == 404, response.text
    assert _counted(machine_metrics, "switch.hosted.controller_errors") == {}
