"""Switch Cloud machines that run the agent controller, end to end against Postgres.

The hosted controller prepares a cloud machine; Core hands it a
one-time enrollment code (the same one on every retry of a revision); the
controller enrolls with it and becomes the machine's, as a Switch Cloud
controller; its status reports make the machine ready; and the managed agents
placed on it are the machine's agents.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import box_cluster_on
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentControllerEnrollmentCode,
    CloudMachine,
    MachineWorkspace,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineStore,
    bump_revision,
    ever_hosted,
    lock_claims,
    workspace_on,
    workspaces_on,
)
from switch_core.gateway import (
    cloud_controllers,
    hosted_controller,
    hosted_machines,
    hosted_sweep,
)
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.cloud_controllers import (
    set_cloud_enrollment,
    wake_controller_machine,
)
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
)
from switch_core.gateway.hosted_controller import router as controller_router
from switch_core.gateway.hosted_machines import router as machines_router
from switch_core.logging_context import STRUCTURED_FIELDS
from switch_core.management.placement import placement_refusal
from switch_core.observability.hosted import reconciler_watch
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.process_lease import ProcessLeases
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import tenant_scope
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    box_takes_its_workspace,
    no_revoke,
    place_managed_agent,
)
from tests.switch_core.management.harness import (
    TEST_KEYRING,
    Harness,
    add_member,
    bearer,
    build_harness,
    cookies_for,
    create_managed_agent,
    enroll_console,
    ensure_connected,
    platform,
    provider,
    report_status,
    status_report,
)
from tests.telemetry_records import RecordingSink, recording_telemetry

TOKEN = "SYNTHETIC-CLOUD-CONTROLLER-CREDENTIAL-0123456789"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
API_ENDPOINT = "https://switch.example.test/api/agent"
FIXTURES = Path(__file__).parent.parent / "fixtures" / "hosted_machines"


@pytest.fixture(autouse=True)
def _no_enrollment_left_installed() -> Iterator[None]:
    """Building management installs it process-wide; take it away again."""
    set_cloud_enrollment(None)
    yield
    set_cloud_enrollment(None)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


@pytest.fixture
def hosted_metrics() -> Iterator[MetricsRegistry]:
    """An installed metrics registry, as with OTLP configured."""
    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


def _metric_points(registry: MetricsRegistry, name: str) -> list[tuple[dict, float]]:
    found: list[tuple[dict, float]] = []
    for payload in registry.collect():
        if payload.name != name:
            continue
        found += [(dict(p.attributes), p.value) for p in payload.numbers]
        found += [(dict(h.attributes), h.total) for h in payload.histograms]
    return found


def _hosted_app(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> httpx.AsyncClient:
    app = FastAPI()
    app.state.hosted_controller_settings = HostedControllerSettings(
        allowed_tenant_ids=[require_tenant_id()],
        allowed_user_ids=["*"] if box_cluster_on() else None,
        token=TOKEN,
        agent_api_endpoint=API_ENDPOINT,
    )
    app.include_router(controller_router)
    app.include_router(machines_router)
    config = SimpleNamespace(
        keyring=TEST_KEYRING,
        hosted_idle_stop_minutes=30,
        hosted_disk_retention_days=7,
        # No onboarding grace unless a test asks: today's rules.
        hosted_onboarding_grace_hours=0,
        hosted_launch_capacity=1,
        hosted_launch_capacity_per_workspace=0,
        hosted_boxes_per_person=0,
        hosted_pool_size=0,
        hosted_provisions_per_minute=5,
        hosted_box_ceiling=50,
        hosted_agents_enabled=True,
        third_party_avatars_enabled=True,
    )

    async def session():
        async with session_factory() as opened:
            yield opened

    async def current_user():
        return owner

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_config] = lambda: config
    app.dependency_overrides[get_current_user] = current_user
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://switch.example.test"
    )


async def _swept(
    session_factory: async_sessionmaker[AsyncSession], hosted: httpx.AsyncClient
) -> None:
    """Core's own pass of the sweep (`hosted_sweep`), with the hosted app's
    config and settings: the controller's poll itself sweeps nothing."""
    app = hosted._transport.app  # type: ignore[attr-defined]
    config = app.dependency_overrides[get_config]()
    settings = app.state.hosted_controller_settings
    assert await hosted_sweep.sweep_once(session_factory, config, lambda: settings)


async def _claim(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> CloudMachine:
    """The owner's v1 machine, from before the freeze: these tests drive the
    v1 controller's own flow, which existing v1 machines keep (no claim makes
    one now, so the row is marked v1 after it)."""
    async with session_factory() as session:
        await lock_claims(session)
        claimed = await CloudMachineStore().claim(
            session,
            session_factory,
            owner_id=owner.id,
            capacity=1,
            now=datetime.now(UTC),
            revoke=no_revoke,
            per_workspace=0,
            per_person=0,
            pool_pick=None,
        )
        machine = claimed.machine
        machine.backend = "vm"
        await session.commit()
        return machine


async def _machine(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str
) -> CloudMachine:
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        return machine


async def _workspace(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str
) -> MachineWorkspace:
    """The bound workspace's row on the machine."""
    async with session_factory() as session:
        workspace = await workspace_on(session, machine_id)
        assert workspace is not None
        return workspace


def _heartbeat(workspace_id: str, at: datetime, sessions: int) -> dict:
    return {
        "disk": None,
        "memory": None,
        "controllers": {
            workspace_id: {"at": at.isoformat(), "sessions_running": sessions}
        },
    }


async def _update(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str, **values
) -> None:
    async with session_factory() as session:
        machine = await CloudMachineStore().locked(session, machine_id)
        assert machine is not None
        for key, value in values.items():
            setattr(machine, key, value)
        await box_takes_its_workspace(session_factory, machine)
        await session.commit()


async def _new_revision(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str
) -> None:
    async with session_factory() as session:
        machine = await CloudMachineStore().locked(session, machine_id)
        assert machine is not None
        bump_revision(machine, datetime.now(UTC))
        await session.commit()


async def _prepare(hosted: httpx.AsyncClient, machine_id: str) -> dict:
    response = await hosted.post(
        f"/hosted-controller/machines/{machine_id}/prepare", headers=HEADERS
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _enroll(client: httpx.AsyncClient, code: str) -> dict:
    response = await client.post(
        "/v1/management/controllers/enroll",
        json={
            "proof": {"kind": "enrollment_code", "code": code},
            "controller": {
                "kind": "daemon",
                "name": "ip-10-0-0-1",
                "platform": platform(),
                "version": "0.1.1",
            },
        },
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _connected(
    client: httpx.AsyncClient, harness: Harness, owner: User, enrolled: dict
) -> SimpleNamespace:
    """The enrolled controller, with a token, connected and reporting as a running one."""
    token = await client.post(
        f"/v1/management/controllers/{enrolled['controller_id']}/token",
        json={"credential": enrolled["credential"]},
    )
    assert token.status_code == 200, token.text
    controller = SimpleNamespace(
        controller_id=enrolled["controller_id"],
        credential=enrolled["credential"],
        access_token=token.json()["access_token"],
        owner=owner,
        harness=harness,
        headers=bearer(token.json()["access_token"]),
    )
    await report_status(client, controller, 1)  # type: ignore[arg-type]
    return controller


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> RecordingSink:
    """What the cloud machine routes and the controller's reports send."""
    service, sink = recording_telemetry()
    for module in (cloud_controllers, hosted_controller, hosted_machines):
        monkeypatch.setattr(module, "current_telemetry", lambda: service)
    return sink


class TestControllerMachines:
    async def test_a_machine_enrolls_its_controller_with_a_code_core_hands_over(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            first = await _prepare(hosted, machine.id)
            retried = await _prepare(hosted, machine.id)
            assert first["bundle_revision"] == first["revision"]
            assert first["api_endpoint"] == API_ENDPOINT
            [entry] = first["controllers"]
            code = entry["enrollment_code"]
            assert code.startswith("swce_")
            assert entry["id"] is None
            assert (
                entry["key"]
                == (await _workspace(harness.session_factory, machine.id)).id
            )
            # A retry of the same revision hands over the same code.
            assert retried["controllers"] == first["controllers"]
            assert "machine_capability" not in first
            # The shape the hosted controller is tested against.
            fixture = json.loads(
                (FIXTURES / "prepare_controller_response.json").read_text()
            )
            assert set(first) == set(fixture)
            assert set(entry) == set(fixture["controllers"][0])

            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                again = await client.post(
                    "/v1/management/controllers/enroll",
                    json={
                        "proof": {"kind": "enrollment_code", "code": code},
                        "controller": {
                            "kind": "daemon",
                            "name": "x",
                            "platform": platform(),
                            "version": "0.1.1",
                        },
                    },
                )
            assert again.status_code == 401, again.text
            async with harness.session_factory() as session:
                controller = await session.get(
                    AgentController, enrolled["controller_id"]
                )
                assert controller is not None
                assert controller.kind == "ec2"
                assert controller.name == "Switch Cloud"
            assert (
                await _workspace(harness.session_factory, machine.id)
            ).controller_id == (enrolled["controller_id"])

            await _new_revision(harness.session_factory, machine.id)
            enrolled_since = await _prepare(hosted, machine.id)
            assert enrolled_since["controllers"] == [
                {
                    "key": entry["key"],
                    "id": enrolled["controller_id"],
                    "enrollment_code": None,
                }
            ]

    async def test_a_machine_serving_two_workspaces_enrolls_a_controller_in_each(
        self, harness: Harness
    ) -> None:
        factory = harness.session_factory
        owner = await add_member(factory, "ada")
        async with factory() as session:
            await add_tenant(session, "tenant-b")
            await session.commit()
        with tenant_scope("tenant-b"):
            async with factory() as session:
                session.add(
                    TenantMember(tenant_id="tenant-b", user_id=owner.id, role="member")
                )
                await session.commit()
        machine = await _claim(factory, owner)
        with tenant_scope("tenant-b"):
            joined = await _claim(factory, owner)
            there = await _workspace(factory, machine.id)
        assert joined.id == machine.id
        here = await _workspace(factory, machine.id)
        async with _hosted_app(factory, owner) as hosted:
            prepared = await _prepare(hosted, machine.id)
            assert prepared["revision"] == 2
            first, second = prepared["controllers"]
            assert (first["key"], second["key"]) == (here.id, there.id)
            assert first["id"] is None and second["id"] is None
            assert first["enrollment_code"] != second["enrollment_code"]
            # Each code is minted in the workspace its controller enrolls in.
            for tenant_id, workspace in ((TENANT_ZERO_ID, here), ("tenant-b", there)):
                with tenant_scope(tenant_id):
                    async with factory() as session:
                        codes = list(
                            await session.scalars(
                                select(AgentControllerEnrollmentCode).where(
                                    AgentControllerEnrollmentCode.machine_workspace_id
                                    == workspace.id
                                )
                            )
                        )
                assert [(code.tenant_id, code.owner_id) for code in codes] == [
                    (tenant_id, owner.id)
                ]

            async with harness.client() as client:
                enrolled = await _enroll(client, second["enrollment_code"])
            assert (await _workspace(factory, machine.id)).controller_id is None
            with tenant_scope("tenant-b"):
                assert (await _workspace(factory, machine.id)).controller_id == (
                    enrolled["controller_id"]
                )
                async with factory() as session:
                    controller = await session.get(
                        AgentController, enrolled["controller_id"]
                    )
                    assert controller is not None
                    assert (controller.tenant_id, controller.kind) == (
                        "tenant-b",
                        "ec2",
                    )
            again = await _prepare(hosted, machine.id)
            assert again["controllers"] == [
                first,
                {
                    "key": there.id,
                    "id": enrolled["controller_id"],
                    "enrollment_code": None,
                },
            ]

    async def test_its_status_reports_make_it_ready_and_its_agents_are_the_machines(
        self,
        harness: Harness,
        reported: RecordingSink,
        hosted_metrics: MetricsRegistry,
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                token = await client.post(
                    f"/v1/management/controllers/{enrolled['controller_id']}/token",
                    json={"credential": enrolled["credential"]},
                )
                assert token.status_code == 200, token.text
                controller = SimpleNamespace(
                    controller_id=enrolled["controller_id"],
                    credential=enrolled["credential"],
                    access_token=token.json()["access_token"],
                    owner=owner,
                    harness=harness,
                    headers=bearer(token.json()["access_token"]),
                )
                # Not ready before the machine was seen running at this revision.
                await report_status(client, controller, 1)  # type: ignore[arg-type]
                assert (await _machine(harness.session_factory, machine.id)).state == (
                    "provisioning"
                )
                await _update(
                    harness.session_factory,
                    machine.id,
                    running_observed_at=datetime.now(UTC),
                )
                await report_status(client, controller, 2)  # type: ignore[arg-type]
                ready = await _machine(harness.session_factory, machine.id)
                assert ready.state == "ready"
                assert ready.heartbeat is not None
                assert ready.heartbeat["disk"]["total_bytes"] > 0
                (became_ready,) = reported.events("cloud_machine_ready")
                assert became_ready["new_machine"] is True
                assert isinstance(became_ready["provisioning_seconds"], float)
                assert became_ready["provisioning_seconds"] >= 0
                await report_status(client, controller, 3)  # type: ignore[arg-type]
                assert len(reported.events("cloud_machine_ready")) == 1
                # The report keeps its counts for the hosted metrics, and the
                # machine becoming ready is counted.
                (report_kept,) = ready.heartbeat["controllers"].values()
                assert set(report_kept["metrics"]) == {
                    "agents",
                    "stopped",
                    "sessions_running",
                    "sessions_max",
                    "login_problems",
                }
                # One collection: it hands over a histogram's points once.
                collected = list(hosted_metrics.collect())
                events = [
                    (dict(p.attributes), p.value)
                    for payload in collected
                    if payload.name == "switch.hosted.machine_events"
                    for p in payload.numbers
                ]
                assert ({"event": "ready", "reason": "new", "backend": "vm"}, 1.0) in (
                    events
                )
                # A new machine's time from request to first report, once.
                (provisioned,) = [
                    h
                    for payload in collected
                    if payload.name == "switch.hosted.provision_seconds"
                    for h in payload.histograms
                ]
                assert dict(provisioned.attributes) == {"backend": "vm"}
                assert provisioned.count == 1
                assert provisioned.total >= 0
                # Up again at the same revision: ready before, so not new,
                # and not timed.
                await _update(
                    harness.session_factory,
                    machine.id,
                    state="provisioning",
                    running_observed_at=datetime.now(UTC),
                )
                await report_status(client, controller, 4)  # type: ignore[arg-type]
                assert reported.events("cloud_machine_ready")[1] == {
                    "new_machine": False,
                    "backend": "vm",
                }
                # A's metric agrees: the second ready is a restart.
                restarted = [
                    (dict(p.attributes), p.value)
                    for payload in hosted_metrics.collect()
                    if payload.name == "switch.hosted.machine_events"
                    for p in payload.numbers
                ]
                assert (
                    {"event": "ready", "reason": "restart", "backend": "vm"},
                    1.0,
                ) in restarted

                created = await create_managed_agent(
                    client,
                    owner,
                    name="reviewer",
                    controller_id=enrolled["controller_id"],
                )
                assert created.status_code == 201, created.text
            summary = await hosted.get(f"/hosted-machines/{machine.id}")
            assert summary.status_code == 200, summary.text
            assert summary.json()["controller_id"] == enrolled["controller_id"]
            assert summary.json()["agents"] == [created.json()["agent_id"]]

    async def test_a_revoked_controller_is_replaced_by_enrolling_again(
        self, harness: Harness
    ) -> None:
        """Revoked as deleting its owner's account does: nobody removes a
        cloud device through the routes (`service.refuse_cloud`)."""
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                first = await _enroll(client, code)
                await _connected(client, harness, owner, first)
                created = await create_managed_agent(
                    client, owner, name="reviewer", controller_id=first["controller_id"]
                )
                assert created.status_code == 201, created.text
                before = (await _machine(harness.session_factory, machine.id)).revision
                refused = await client.delete(
                    f"/gateway/management/controllers/{first['controller_id']}",
                    cookies=cookies_for(owner),
                )
                assert refused.status_code == 409, refused.text
                assert refused.json()["error"]["code"] == "cloud_managed"
                async with tenant_session(
                    harness.session_factory, TENANT_ZERO_ID
                ) as session:
                    await harness.management.service.revoke_controller(
                        session, TENANT_ZERO_ID, owner.id, first["controller_id"]
                    )
                assert (
                    await _machine(harness.session_factory, machine.id)
                ).revision == before + 1
                [prepared] = (await _prepare(hosted, machine.id))["controllers"]
                assert prepared["id"] is None
                second_code = prepared["enrollment_code"]
                assert second_code not in {None, code}
                second = await _enroll(client, second_code)
                agent = await client.get(
                    f"/gateway/management/agents/{created.json()['agent_id']}",
                    cookies=cookies_for(owner),
                )
                assert agent.status_code == 200, agent.text
                assert agent.json()["controller_id"] == second["controller_id"]
            assert (
                await _workspace(harness.session_factory, machine.id)
            ).controller_id == (second["controller_id"])
            summary = await hosted.get(f"/hosted-machines/{machine.id}")
            assert summary.json()["agents"] == [created.json()["agent_id"]]

    async def test_an_agentless_machine_is_retained_only_once_its_agents_are_gone(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                await _connected(client, harness, owner, enrolled)
                created = await create_managed_agent(
                    client,
                    owner,
                    name="reviewer",
                    controller_id=enrolled["controller_id"],
                    desired_state="stopped",
                )
                assert created.status_code == 201, created.text
        store = CloudMachineStore()
        async with harness.session_factory() as session:
            locked = await store.locked(session, machine.id)
            assert locked is not None
            workspaces = await workspaces_on(harness.session_factory, machine.id)
            assert [workspace.agent_count for workspace in workspaces] == [1]
            assert not await store.retain_if_empty(
                locked, workspaces, retention_days=7, now=datetime.now(UTC)
            )
            assert ever_hosted(workspaces)
            await session.commit()
        async with harness.client() as client:
            deleted = await client.delete(
                f"/gateway/management/agents/{created.json()['agent_id']}",
                cookies=cookies_for(owner),
            )
            assert deleted.status_code == 200, deleted.text
        async with harness.session_factory() as session:
            locked = await store.locked(session, machine.id)
            assert locked is not None
            workspaces = await workspaces_on(harness.session_factory, machine.id)
            assert [workspace.agent_count for workspace in workspaces] == [0]
            now = datetime.now(UTC)
            assert await store.retain_if_empty(
                locked, workspaces, retention_days=7, now=now
            )
            assert (locked.desired_state, locked.retain_until) == (
                "retained",
                now + timedelta(days=7),
            )

    @pytest.mark.parametrize(
        ("heartbeat_age", "sessions", "sleeps"),
        [
            (timedelta(minutes=1), 0, True),
            (timedelta(minutes=1), 2, False),
            # A machine that stopped reporting is not known to be idle.
            (timedelta(hours=1), 0, False),
        ],
    )
    async def test_a_controller_machine_sleeps_once_its_reports_say_it_is_idle(
        self, harness: Harness, heartbeat_age, sessions, sleeps
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        workspace = await _workspace(harness.session_factory, machine.id)
        now = datetime.now(UTC)
        await _update(
            harness.session_factory,
            machine.id,
            state="ready",
            active_at=now - timedelta(hours=2),
            heartbeat=_heartbeat(workspace.id, now - heartbeat_age, sessions),
            heartbeat_at=now - heartbeat_age,
        )
        async with _hosted_app(harness.session_factory, owner) as hosted:
            await _swept(harness.session_factory, hosted)
            listed = await hosted.get("/hosted-controller/machines", headers=HEADERS)
        assert listed.status_code == 200, listed.text
        after = await _machine(harness.session_factory, machine.id)
        if sleeps:
            # With no agent on it, an idle machine is released rather than stopped.
            assert after.desired_state == "retained"
        else:
            assert after.desired_state == "running"

    async def test_an_idle_machine_with_agents_is_put_to_sleep(
        self,
        harness: Harness,
        reported: RecordingSink,
        hosted_metrics: MetricsRegistry,
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                await _connected(client, harness, owner, enrolled)
                created = await create_managed_agent(
                    client,
                    owner,
                    name="reviewer",
                    controller_id=enrolled["controller_id"],
                )
                assert created.status_code == 201, created.text
            now = datetime.now(UTC)
            workspace = await _workspace(harness.session_factory, machine.id)
            await _update(
                harness.session_factory,
                machine.id,
                state="ready",
                active_at=now - timedelta(hours=2),
                heartbeat=_heartbeat(workspace.id, now, 0),
                heartbeat_at=now,
            )
            await _swept(harness.session_factory, hosted)
            listed = await hosted.get("/hosted-controller/machines", headers=HEADERS)
        assert listed.status_code == 200, listed.text
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("stopped", "idle")
        assert reported.events("cloud_machine_idle_stopped") == [{}]
        assert reported.events("cloud_machine_stopped") == []
        assert ({"event": "stopped", "reason": "idle", "backend": "vm"}, 1.0) in (
            _metric_points(hosted_metrics, "switch.hosted.machine_events")
        )
        # The poll is the reconciler calling: this process has heard from it.
        hosted_metrics.register_observer(reconciler_watch().readings)
        ((_, silence),) = _metric_points(
            hosted_metrics, "switch.hosted.reconciler_silence"
        )
        assert 0.0 <= silence < 60.0

    async def test_a_message_or_a_placement_wakes_a_sleeping_machine(
        self, harness: Harness, reported: RecordingSink
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
        await _update(
            harness.session_factory,
            machine.id,
            state="stopped",
            desired_state="stopped",
            stop_reason="idle",
        )
        before = await _machine(harness.session_factory, machine.id)
        async with harness.session_factory() as session:
            woken = await wake_controller_machine(
                session, enrolled["controller_id"], datetime.now(UTC), "message"
            )
            await session.commit()
        assert woken is not None
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("running", None)
        assert after.revision == before.revision + 1

        await _update(
            harness.session_factory,
            machine.id,
            desired_state="stopped",
            stop_reason="owner",
        )
        async with harness.session_factory() as session:
            await wake_controller_machine(
                session, enrolled["controller_id"], datetime.now(UTC), "message"
            )
            await session.commit()
        # A machine its owner stopped stays stopped.
        assert (await _machine(harness.session_factory, machine.id)).desired_state == (
            "stopped"
        )

        await _update(harness.session_factory, machine.id, stop_reason="admin")
        async with harness.session_factory() as session:
            await wake_controller_machine(
                session, enrolled["controller_id"], datetime.now(UTC), "message"
            )
            await session.commit()
        held = await _machine(harness.session_factory, machine.id)
        assert (held.desired_state, held.stop_reason) == ("stopped", "admin")
        assert reported.events("cloud_machine_woken") == [{"trigger": "message"}]

    async def test_a_woken_machine_counts_as_expected_only_once_it_reports(
        self, harness: Harness
    ) -> None:
        """Observability: through the real wake and status paths, a woken
        machine reads expected 0 while it is `provisioning`, and expected 1
        with reporting 1 once its first status report makes it ready. So a
        booting machine never counts as expected but silent."""
        from switch_core.observability.hosted import MachineRow, snapshot_of

        def gauges(row: CloudMachine) -> tuple[dict[str, int], dict[str, int]]:
            snap = snapshot_of(
                [
                    MachineRow(
                        id=row.id,
                        state=row.state,
                        desired_state=row.desired_state,
                        heartbeat=row.heartbeat,
                        heartbeat_at=row.heartbeat_at,
                        backend=row.backend,
                    )
                ],
                datetime.now(UTC),
            )
            return snap.boxes_expected, snap.boxes_reporting

        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                token = await client.post(
                    f"/v1/management/controllers/{enrolled['controller_id']}/token",
                    json={"credential": enrolled["credential"]},
                )
                assert token.status_code == 200, token.text
                controller = SimpleNamespace(
                    controller_id=enrolled["controller_id"],
                    credential=enrolled["credential"],
                    access_token=token.json()["access_token"],
                    owner=owner,
                    harness=harness,
                    headers=bearer(token.json()["access_token"]),
                )
                # Asleep for idleness, its last report long gone.
                await _update(
                    harness.session_factory,
                    machine.id,
                    state="ready",
                    desired_state="stopped",
                    stop_reason="idle",
                    heartbeat_at=datetime.now(UTC) - timedelta(hours=2),
                )
                async with harness.session_factory() as session:
                    woken = await wake_controller_machine(
                        session, enrolled["controller_id"], datetime.now(UTC), "message"
                    )
                    await session.commit()
                assert woken is not None
                booting = await _machine(harness.session_factory, machine.id)
                assert (booting.state, booting.desired_state) == (
                    "provisioning",
                    "running",
                )
                kind = booting.backend
                assert gauges(booting) == ({"vm": 0, "box": 0}, {"vm": 0, "box": 0})

                # The reconciler sees it running at the new revision, then its
                # controller's first report makes it ready.
                await _update(
                    harness.session_factory,
                    machine.id,
                    running_observed_at=datetime.now(UTC),
                )
                await report_status(client, controller, 1)  # type: ignore[arg-type]
                ready = await _machine(harness.session_factory, machine.id)
                assert ready.state == "ready"
                expected, reporting = gauges(ready)
                assert expected[kind] == 1
                assert reporting[kind] == 1

    async def test_a_login_problem_is_logged_once_when_it_first_shows(
        self,
        harness: Harness,
        hosted_metrics: MetricsRegistry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A provider login that is missing or expired is counted in the kept
        summary on every report, but logged only on the first report showing
        it, with fixed words and the machine id. Only a provider an agent on
        the controller runs counts: the others' logins are nobody's problem."""
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        providers = [
            provider("claude", auth="expired"),
            provider("codex", installed=False, auth="missing"),
            provider("cursor", auth="missing"),
            provider("opencode"),
        ]
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                token = await client.post(
                    f"/v1/management/controllers/{enrolled['controller_id']}/token",
                    json={"credential": enrolled["credential"]},
                )
                assert token.status_code == 200, token.text
                controller = SimpleNamespace(
                    controller_id=enrolled["controller_id"],
                    credential=enrolled["credential"],
                    access_token=token.json()["access_token"],
                    owner=owner,
                    harness=harness,
                    headers=bearer(token.json()["access_token"]),
                )
                async with harness.session_factory() as session:
                    await place_managed_agent(
                        session,
                        owner_id=owner.id,
                        controller_id=enrolled["controller_id"],
                        name="claude-agent",
                    )
                    await session.commit()
                with caplog.at_level(logging.INFO, logger=cloud_controllers.__name__):
                    for seq in (1, 2):
                        response = await report_status(
                            client,
                            controller,  # type: ignore[arg-type]
                            seq,
                            providers=providers,
                        )
                        assert response.status_code == 200, response.text
        row = await _machine(harness.session_factory, machine.id)
        assert row.heartbeat is not None
        (kept,) = row.heartbeat["controllers"].values()
        assert kept["metrics"]["login_problems"] == {"claude:expired": 1}
        logged = [
            getattr(record, STRUCTURED_FIELDS)
            for record in caplog.records
            if record.name == cloud_controllers.__name__
            and hasattr(record, STRUCTURED_FIELDS)
        ]
        assert logged == [
            {
                "switch": {
                    "event": "hosted.provider_login_problem",
                    "provider": "claude",
                    "reason": "expired",
                    "machine": machine.id,
                }
            }
        ]

    async def test_a_new_controller_start_time_counts_as_a_restart(
        self, harness: Harness, hosted_metrics: MetricsRegistry
    ) -> None:
        """The first report with a start time is not a restart, the same
        start time again is not either, and a new one is. A report without one
        (an older controller) counts nothing and forgets the last."""
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                token = await client.post(
                    f"/v1/management/controllers/{enrolled['controller_id']}/token",
                    json={"credential": enrolled["credential"]},
                )
                assert token.status_code == 200, token.text
                controller = SimpleNamespace(
                    controller_id=enrolled["controller_id"],
                    credential=enrolled["credential"],
                    access_token=token.json()["access_token"],
                    owner=owner,
                    harness=harness,
                    headers=bearer(token.json()["access_token"]),
                )
                await ensure_connected(client, controller)  # type: ignore[arg-type]
                starts = [
                    "2026-01-01T11:00:00Z",
                    "2026-01-01T11:00:00+00:00",
                    "2026-01-01T12:30:00Z",
                    None,
                    "2026-01-01T13:00:00Z",
                ]
                for seq, started_at in enumerate(starts, start=1):
                    report = status_report(seq)
                    if started_at is None:
                        del report["controller"]["started_at"]
                    else:
                        report["controller"]["started_at"] = started_at
                    response = await client.put(
                        f"/v1/management/controllers/{enrolled['controller_id']}/status",
                        json=report,
                        headers=controller.headers,
                    )
                    assert response.status_code == 200, response.text
        assert _metric_points(hosted_metrics, "switch.hosted.controller_restarts") == [
            ({"backend": "vm"}, 1.0)
        ]
        row = await _machine(harness.session_factory, machine.id)
        assert row.heartbeat is not None
        (kept,) = row.heartbeat["controllers"].values()
        assert kept["started_at"] == "2026-01-01T13:00:00+00:00"

    async def test_a_controller_off_the_cloud_restarting_counts_nothing(
        self, harness: Harness, hosted_metrics: MetricsRegistry
    ) -> None:
        """Every controller sends its start time, laptops included. Only a
        cloud machine's counts: from any other it's accepted and ignored."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            laptop = await enroll_console(harness, client, owner)
            await ensure_connected(client, laptop)
            for seq, started_at in enumerate(
                ["2026-01-01T11:00:00Z", "2026-01-01T12:30:00Z"], start=1
            ):
                report = status_report(seq)
                report["controller"]["started_at"] = started_at
                response = await client.put(
                    f"/v1/management/controllers/{laptop.controller_id}/status",
                    json=report,
                    headers=laptop.headers,
                )
                assert response.status_code == 200, response.text
        assert _metric_points(hosted_metrics, "switch.hosted.controller_restarts") == []

    async def test_placing_an_agent_on_a_sleeping_machine_wakes_it(
        self, harness: Harness, reported: RecordingSink
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        machine = await _claim(harness.session_factory, owner)
        async with _hosted_app(harness.session_factory, owner) as hosted:
            code = (await _prepare(hosted, machine.id))["controllers"][0][
                "enrollment_code"
            ]
            async with harness.client() as client:
                enrolled = await _enroll(client, code)
                await _connected(client, harness, owner, enrolled)
                await _update(
                    harness.session_factory,
                    machine.id,
                    desired_state="stopped",
                    stop_reason="idle",
                )
                created = await create_managed_agent(
                    client,
                    owner,
                    name="reviewer",
                    controller_id=enrolled["controller_id"],
                )
        assert created.status_code == 201, created.text
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("running", None)
        assert reported.events("cloud_machine_woken") == [{"trigger": "agent_placed"}]


async def test_a_controller_machine_needs_agent_management(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "ada")
    machine = await _claim(session_factory, owner)
    async with _hosted_app(session_factory, owner) as hosted:
        response = await hosted.post(
            f"/hosted-controller/machines/{machine.id}/prepare", headers=HEADERS
        )
    assert response.status_code == 409, response.text
    assert "need agent management" in response.json()["detail"]


def test_a_waking_machine_is_judged_by_its_last_report() -> None:
    now = datetime.now(UTC)
    controller = AgentController(
        owner_id="owner",
        name="Switch Cloud",
        kind="ec2",
        api_key_id="key",
        connected_at=now - timedelta(hours=3),
        disconnected_at=now - timedelta(hours=2),
        last_seen_at=now - timedelta(hours=2),
        status={"providers": [{"provider": "claude", "installed": True, "auth": "ok"}]},
    )
    leases = ProcessLeases(read_at=now, leases={}, read_mono=0.0)
    asleep = placement_refusal(
        controller, "claude", leases=leases, now=now, interval_seconds=60, waking=False
    )
    waking = placement_refusal(
        controller, "claude", leases=leases, now=now, interval_seconds=60, waking=True
    )
    not_installed = placement_refusal(
        controller, "codex", leases=leases, now=now, interval_seconds=60, waking=True
    )
    assert asleep is not None and asleep[0] == "controller_offline"
    assert waking is None
    assert not_installed is not None and not_installed[0] == "provider_not_installed"
