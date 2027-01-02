"""A cloud device updated at its owner's press: the version the device list
shows, who may press Update and when it's offered, the two modes and the
race between the dialog and the server, waiting too long, asking a waiting
update to go now, an asleep box, a wake held mid-move, the operator's
`update` action, a box that doesn't start on the new image, and the limits."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from switch_core.bridges.agent import refusals
from switch_core.bridges.agent.refusals import RefusalGuard
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentSessionActivityItem,
    ApprovalRequest,
    BoxUpdateRequest,
    CloudMachine,
    MachineWorkspace,
    Room,
    ServerAuditEvent,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.stores.hosted_machine_store import workspace_on
from switch_core.db.stores.hosted_pool_store import record_operator
from switch_core.delivery.restart_notice import UPDATE_NOTICE_TEXT
from switch_core.gateway import hosted_provisioner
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
from switch_core.gateway.hosted_machines import router as machines_router
from switch_core.gateway.hosted_provisioner import router as provisioner_router
from switch_core.observability.hosted import rollout_readings
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import tenant_scope
from switch_core.visibility import box_update_now
from switch_core.visibility.alerts import open_alerts as box_update_now_alerts
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_update_notice import update_now_ended_text
from switch_core.visibility.box_update_now import (
    DAILY_LIMIT,
    START_WITHIN,
    WAIT_FOR_IDLE,
    held_back_text,
    sweep_update_requests,
)
from switch_core.visibility.dependencies import set_process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKey
from tests.switch_core.gateway.test_app_route_mounting import _app as _gateway_app
from tests.switch_core.gateway.test_hosted_controller import (
    TEST_KEYRING,
    TOKEN,
    FakeEnrollment,
)
from tests.switch_core.hosted_machine_helpers import (
    link_controller,
    place_managed_agent,
    seed_machine,
)

PROVISIONER = "SYNTHETIC-PROVISIONER-CREDENTIAL-FOR-TESTS"
KEY = KeyedIdKey(b"a-made-up-test-key-of-thirty-two-bytes-or-more", "k1")
OLD = "sha256:" + "b" * 64
NEW = "sha256:" + "a" * 64
NEW_SHORT = "a" * 12


class Notices:
    """The owner emails the sweep sends, by what it says."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, **ending) -> None:  # type: ignore[no-untyped-def]
        self.calls.append(ending)


class Posts:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, tenant_id, agent_id, room_id, body, **kwargs) -> str:  # type: ignore[no-untyped-def]
        self.calls.append(
            {"agent_id": agent_id, "room_id": room_id, "body": body, **kwargs}
        )
        return "$notice"


@pytest.fixture
async def app(session_factory, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(refusals, "_DEFAULT", RefusalGuard())
    async with session_factory() as session:
        owner = User(
            name="owner", email=f"o-{uuid.uuid4().hex[:6]}@example.com", role="user"
        )
        admin = User(
            name="admin", email=f"a-{uuid.uuid4().hex[:6]}@example.com", role="user"
        )
        session.add_all([owner, admin])
        await session.flush()
        session.add_all(
            [
                TenantMember(
                    tenant_id=require_tenant_id(), user_id=owner.id, role="member"
                ),
                TenantMember(
                    tenant_id=require_tenant_id(), user_id=admin.id, role="admin"
                ),
            ]
        )
        machine = await seed_machine(
            session,
            owner_id=owner.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        controller = await link_controller(session, machine)
        agent = await place_managed_agent(
            session, owner_id=owner.id, controller_id=controller.id, name="worker"
        )
        await session.commit()
    settings = HostedControllerSettings(
        allowed_tenant_ids=[require_tenant_id()],
        allowed_user_ids=["*"],
        token=TOKEN,
        provisioner_token=PROVISIONER,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )
    config = SimpleNamespace(
        keyring=TEST_KEYRING,
        hosted_agents_enabled=True,
        hosted_launch_capacity=5,
        hosted_pool_size=0,
    )
    api = FastAPI()
    api.state.hosted_controller_settings = settings
    api.include_router(machines_router)
    api.include_router(provisioner_router)
    viewer = {"user": owner}

    async def session_dep():  # type: ignore[no-untyped-def]
        async with session_factory() as opened:
            yield opened

    async def current_user():  # type: ignore[no-untyped-def]
        if viewer["user"] is None:
            raise HTTPException(401, "Not signed in.")
        return viewer["user"]

    api.dependency_overrides[get_session] = session_dep
    api.dependency_overrides[get_session_factory] = lambda: session_factory
    api.dependency_overrides[get_config] = lambda: config
    api.dependency_overrides[get_current_user] = current_user
    set_cloud_enrollment(FakeEnrollment())
    set_process_keyed_id_key(KEY)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url="https://switch.example.com",
        ) as client:
            state = SimpleNamespace(
                client=client,
                factory=session_factory,
                machine_id=machine.id,
                controller_id=controller.id,
                agent_id=agent.agent_id,
                owner=owner,
                admin=admin,
                viewer=viewer,
                api=api,
                posts=Posts(),
                notices=Notices(),
            )
            await _operator(state)
            await _box(state, image=OLD)
            yield state
    finally:
        set_cloud_enrollment(None)
        set_process_keyed_id_key(None)


# ── helpers ──────────────────────────────────────────────────────────────────


async def _operator(
    app,  # type: ignore[no-untyped-def]
    *,
    canaries_passed: bool | None = True,
    canaries_configured: bool | None = True,
    blocked: tuple[str, ...] = (),
    capabilities: tuple[str, ...] = ("box_keyed_names", "pool", "bind", "update"),
    names: dict[str, str] | None = None,
    stage: str = "rest",
) -> None:
    rollout: dict = {
        "image": NEW_SHORT,
        "stage": stage,
        "boxes": {},
        "blocked": list(blocked),
    }
    if canaries_passed is not None:
        rollout["canaries_passed"] = canaries_passed
    if canaries_configured is not None:
        rollout["canaries_configured"] = canaries_configured
    rollout["image_names"] = {NEW: "0.3.0", OLD: "0.2.9"} if names is None else names
    async with app.factory() as session:
        await record_operator(
            session,
            template_revision=None,
            capabilities=list(capabilities),
            now=datetime.now(UTC),
            rollout=rollout,
        )
        await session.commit()


async def _box(app, **values) -> None:  # type: ignore[no-untyped-def]
    """Set the machine's fields; `image` is the digest the scaler reports."""
    image = values.pop("image", None)
    reported_at = values.pop("reported_at", None)
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        for name, value in values.items():
            setattr(machine, name, value)
        if image is not None or reported_at is not None:
            heartbeat = dict(machine.heartbeat or {})
            box = dict(heartbeat.get("box") or {})
            if image is not None:
                box["image"] = image
            heartbeat["box"] = box
            machine.heartbeat = heartbeat
            if reported_at is not None:
                machine.heartbeat_at = reported_at
        await session.commit()


async def _machine(app) -> CloudMachine:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        return machine


async def _requests(app) -> list[BoxUpdateRequest]:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        return list(
            (
                await session.scalars(
                    select(BoxUpdateRequest)
                    .where(BoxUpdateRequest.machine_id == app.machine_id)
                    .order_by(BoxUpdateRequest.started_at)
                )
            ).all()
        )


async def _request(app) -> BoxUpdateRequest:  # type: ignore[no-untyped-def]
    found = await _requests(app)
    assert found
    return found[-1]


async def _turn(
    app,  # type: ignore[no-untyped-def]
    status: str = "running",
    *,
    room_id: str | None = None,
    at: datetime | None = None,
    started: datetime | None = None,
) -> None:
    """A turn on the box's agent, last reported `at` (now by default): one
    still reporting then counts as running then."""
    now = at or datetime.now(UTC)
    async with app.factory() as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=app.agent_id,
                session_id="s1",
                turn_id=f"t-{uuid.uuid4().hex[:6]}",
                item_id="turn",
                kind="turn",
                revision=1,
                status=status,
                title="",
                text="",
                command_id="cmd-1",
                room_id=room_id,
                thread_id="sw_ask",
                message_id="sw_ask",
                occurred_at=started or now,
                updated_at=now,
            )
        )
        await session.commit()


async def _press(app, mode: str = "when_idle", seen_busy: bool = False, **extra):  # type: ignore[no-untyped-def]
    return await app.client.post(
        f"/hosted-machines/{app.machine_id}/update",
        json={"mode": mode, "seen_busy": seen_busy, **extra},
    )


async def _sweep(app, at: datetime | None = None) -> None:  # type: ignore[no-untyped-def]
    await sweep_update_requests(
        app.factory, app.posts, app.notices, KEY, at or datetime.now(UTC)
    )


async def _version(app) -> dict:  # type: ignore[no-untyped-def]
    listed = await app.client.get("/hosted-machines")
    assert listed.status_code == 200, listed.text
    (machine,) = listed.json()["machines"]
    return machine["version"]


def _bearer() -> dict[str, str]:
    return {"Authorization": "Bearer " + PROVISIONER}


async def _claim(app, capabilities=("box_keyed_names", "pool", "bind", "update")):  # type: ignore[no-untyped-def]
    return await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "capabilities": list(capabilities),
            # What a current operator says with every claim.
            "rollout": {
                "image": NEW_SHORT,
                "stage": "rest",
                "boxes": {},
                "blocked": [],
            },
            "rollout_canaries_passed": True,
            "rollout_canaries_configured": True,
            "image_names": {NEW: "0.3.0", OLD: "0.2.9"},
        },
    )


async def _report(
    app, claimed: dict, result: str = "done", failed_at: str | None = None
):  # type: ignore[no-untyped-def]
    return await app.client.post(
        f"/hosted-provisioner/actions/{claimed['action_id']}/result",
        headers=_bearer(),
        json={
            "result": result,
            "namespace": claimed["namespace"],
            "failed_at": failed_at,
            "claim_token": claimed["claim_token"],
        },
    )


async def _to_action(app) -> None:  # type: ignore[no-untyped-def]
    """The box seen asleep, and the sweep writing the operator's action."""
    await _box(app, state="stopped")
    await _sweep(app)
    assert (await _request(app)).action_id is not None


async def _moved(app, result: str = "done", failed_at: str | None = None) -> dict:  # type: ignore[no-untyped-def]
    claimed = await _claim(app)
    assert claimed.status_code == 200, claimed.text
    body = claimed.json()
    reported = await _report(app, body, result, failed_at)
    assert reported.status_code == 204, reported.text
    return body


async def _presses(app) -> list[dict]:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        rows = await session.scalars(
            select(ServerAuditEvent)
            .where(
                ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_UPDATE_NOW.value
            )
            .order_by(ServerAuditEvent.occurred_at)
        )
        return [
            {"actor": row.actor_user_id, "target": row.target_id, **(row.details or {})}
            for row in rows.all()
        ]


# ── what the list shows ─────────────────────────────────────────────────────


async def test_the_list_shows_the_versions_by_name_and_offers_update_to_the_owner(
    app,
) -> None:  # type: ignore[no-untyped-def]
    assert await _version(app) == {
        "held_back": False,
        "current": "0.2.9",
        "target": "0.3.0",
        "up_to_date": False,
        "on_hold": False,
        "update_available": True,
        "can_update": True,
        "busy_agents": 0,
        "update": None,
    }
    await _turn(app)
    assert (await _version(app))["busy_agents"] == 1


async def test_an_unnamed_image_is_never_shown_as_a_digest(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """No release name (an operator with none configured): "an older
    version" in the apps, never a digest."""
    await _operator(app, names={})
    version = await _version(app)
    assert (version["current"], version["target"]) == (None, None)
    assert version["update_available"] is True
    await _box(app, image=NEW)
    version = await _version(app)
    assert (
        version["current"],
        version["target"],
        version["update_available"],
        version["up_to_date"],
    ) == (None, None, False, True)


async def test_an_operator_from_before_offers_no_update(app) -> None:  # type: ignore[no-untyped-def]
    """No `update` capability and no canary word: the list still shows the
    versions, and nothing is offered or taken."""
    await _operator(
        app, canaries_passed=None, capabilities=("box_keyed_names",), names={}
    )
    version = await _version(app)
    assert (version["update_available"], version["can_update"]) == (False, False)
    refused = await _press(app)
    assert refused.status_code == 409
    assert refused.json()["code"] == "not_available"


async def test_someone_else_never_may_update_it(app) -> None:  # type: ignore[no-untyped-def]
    app.viewer["user"] = app.admin
    refused = await _press(app)
    assert refused.status_code == 404, refused.text
    assert refused.json()["code"] == "not_found"
    assert await _requests(app) == []
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        workspace = await workspace_on(session, app.machine_id)
        assert machine is not None and workspace is not None
        version = await box_update_now.version_view(
            session, machine, workspace, app.admin.id, datetime.now(UTC)
        )
    assert version["update_available"] is True
    assert version["can_update"] is False
    # Nothing recorded of a move nobody may make.
    assert await _presses(app) == []


@pytest.mark.parametrize(
    "rollout",
    [
        {"canaries_passed": False},
        {"canaries_passed": False, "stage": "critical"},
        {"blocked": ("paused",)},
        {"blocked": ("stopped_box_not_ready",)},
        {"blocked": ("waiting_on_canaries",)},
        # An operator that doesn't say whether it takes a press (one from
        # before): never offered.
        {"canaries_passed": None},
    ],
)
async def test_update_waits_for_the_operator_s_word_and_never_runs_while_paused_or_stopped(
    app,
    rollout,  # type: ignore[no-untyped-def]
) -> None:
    await _operator(app, **rollout)
    version = await _version(app)
    assert version["target"] == "0.3.0"
    assert (version["update_available"], version["can_update"]) == (False, False)
    assert version["on_hold"] is bool(
        set(rollout.get("blocked", ())) - {"waiting_on_canaries"}
    )
    refused = await _press(app, "now", True)
    assert refused.status_code == 409
    assert refused.json()["code"] == "not_available"


async def test_update_is_offered_and_taken_with_no_canaries(app) -> None:  # type: ignore[no-untyped-def]
    """No canary boxes needed: an operator that says it takes a press (from
    publication on) has Update offered and taken, whatever it says of
    canaries."""
    await _operator(app, canaries_passed=True, canaries_configured=False)
    version = await _version(app)
    assert (version["update_available"], version["can_update"]) == (True, True)
    assert version["on_hold"] is False
    pressed = await _press(app, "now", False)
    assert pressed.status_code in (200, 202), pressed.text


@pytest.mark.parametrize(
    "held", ["paused", "suspended", "admin", "turned_off", "migration"]
)
async def test_a_held_box_is_never_offered_or_updated(app, held) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason=held, state="stopped")
    assert (await _version(app))["can_update"] is False
    refused = await _press(app)
    assert refused.json()["code"] == "not_available"


# ── when idle ───────────────────────────────────────────────────────────────


async def test_an_idle_box_sleeps_moves_wakes_and_is_done(app) -> None:  # type: ignore[no-untyped-def]
    pressed = await _press(app)
    assert pressed.status_code == 202, pressed.text
    body = pressed.json()
    assert body["downgraded"] is False
    assert body["version"]["update"]["state"] == "waiting"
    assert body["version"]["update"]["mode"] == "when_idle"
    assert body["version"]["update"]["wait_until"] is not None

    await _sweep(app)
    machine = await _machine(app)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
    assert (await _request(app)).state == "restarting"
    assert (await _version(app))["update"]["state"] == "restarting"

    # The operator gets nothing until the box is seen asleep.
    assert (await _claim(app)).status_code == 204
    await _to_action(app)
    claimed = await _moved(app)
    assert claimed["kind"] == "update"
    assert claimed["direction"] == "forward"
    assert claimed["image_digest"] is None
    assert claimed["target_image"] == f"sha256:{NEW_SHORT}"
    assert claimed["user_keyed_id"] is None
    assert claimed["box_keyed_id"] == box_keyed_id_at(KEY, app.machine_id, 0)

    await _sweep(app)
    machine = await _machine(app)
    assert machine.desired_state == "running"
    request = await _request(app)
    assert request.state == "starting"

    # Running the new version before it's seen ready: the update still names
    # where it's going, though the device's own target has gone.
    await _box(app, image=NEW, state="provisioning")
    mid = await _version(app)
    assert (mid["target"], mid["update"]["target"]) == (None, "0.3.0")
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"
    version = await _version(app)
    assert version["current"] == "0.3.0"
    assert version["update"]["state"] == "done"
    outcomes = [(p["phase"], p["outcome"]) for p in await _presses(app)]
    assert outcomes == [("pressed", "accepted"), ("outcome", "done")]
    assert all(
        p["target"] == box_keyed_id_at(KEY, app.machine_id, 0)
        for p in await _presses(app)
    )


async def test_a_busy_box_waits_then_asks_then_waits_again(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app, at=datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=2))
    pressed = await _press(app, "when_idle", True)
    assert pressed.status_code == 202
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    assert (await _machine(app)).desired_state == "running"

    await _sweep(app, datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=1))
    assert (await _request(app)).state == "still_busy"
    assert (await _version(app))["update"]["state"] == "still_busy"
    assert (
        await _machine(app)
    ).desired_state == "running"  # never given up, never cut off

    again = await _press(app, "when_idle", True, keep_waiting=True)
    assert again.status_code == 202, again.text
    request = await _request(app)
    assert request.state == "waiting"
    assert request.wait_until is not None and request.wait_until > datetime.now(
        UTC
    ) + timedelta(minutes=29)
    assert len(await _requests(app)) == 1


async def test_a_still_busy_update_can_go_now(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(
        app,
        at=datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=2),
        started=datetime.now(UTC) - timedelta(minutes=1),
    )
    await _press(app, "when_idle", True)
    await _sweep(app, datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=1))
    assert (await _request(app)).state == "still_busy"
    now = await _press(app, "now", True)
    assert now.status_code == 202
    assert now.json()["downgraded"] is False
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    assert len(await _requests(app)) == 1


# ── now ─────────────────────────────────────────────────────────────────────


async def test_now_stops_running_turns_and_tells_their_rooms(app) -> None:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="r",
            description="",
        )
        session.add(room)
        await session.commit()
        room_id = room.id
    await _turn(app, room_id=room_id)
    pressed = await _press(app, "now", True)
    assert pressed.status_code == 202
    assert pressed.json()["downgraded"] is False
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    assert (await _machine(app)).desired_state == "stopped"
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["interrupted"]
    (post,) = app.posts.calls
    # How many replies were stopped, as a number: never whose.
    assert [p.get("replies_stopped") for p in await _presses(app)][-1] == 1
    assert post["body"] == UPDATE_NOTICE_TEXT
    assert post["room_id"] == room_id
    assert post["client_txn_id"] == "restart:cmd-1"


async def test_now_from_someone_not_shown_busy_agents_waits_instead(app) -> None:  # type: ignore[no-untyped-def]
    """The race: the dialog showed no agent busy, but a turn started since.
    The server takes it as when-idle and says so; the reply runs on."""
    await _turn(app)
    pressed = await _press(app, "now", False)
    assert pressed.status_code == 202
    assert pressed.json()["downgraded"] is True
    assert pressed.json()["version"]["update"]["mode"] == "when_idle"
    # Said on the card after a reload too, not only in the press's answer.
    assert (await _version(app))["update"]["downgraded"] is True
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    assert (await _machine(app)).desired_state == "running"
    assert app.posts.calls == []


async def test_now_never_cuts_off_a_turn_that_started_after_an_unwarned_press(
    app,
) -> None:  # type: ignore[no-untyped-def]
    pressed = await _press(app, "now", False)
    assert pressed.json()["downgraded"] is False
    await _turn(app)  # started between the press and the sweep
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    assert (await _machine(app)).desired_state == "running"
    # The card says an agent started replying, and offers Update now instead,
    # which, warned now, is the same request.
    assert (await _version(app))["update"]["downgraded"] is True
    instead = await _press(app, "now", True)
    assert instead.status_code == 202
    assert instead.json()["version"]["update"]["downgraded"] is False
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    assert len(await _requests(app)) == 1


async def test_asking_a_waiting_update_to_go_now_is_the_same_press(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    switched = await _press(app, "now", True)
    assert switched.status_code == 202
    assert switched.json()["version"]["update"]["mode"] == "now"
    assert len(await _requests(app)) == 1
    outcomes = [p["outcome"] for p in await _presses(app)]
    assert outcomes == ["accepted", "changed"]


async def test_asking_to_go_now_unwarned_while_a_turn_runs_keeps_waiting(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    switched = await _press(app, "now", False)
    assert switched.json()["downgraded"] is True
    assert (await _request(app)).mode == "when_idle"


# ── conflicts and limits ────────────────────────────────────────────────────


async def test_a_press_while_it_restarts_returns_the_running_update(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    for mode in ("when_idle", "now"):
        again = await _press(app, mode, True)
        assert again.status_code == 202, again.text
        assert again.json()["version"]["update"]["state"] == "restarting"
    assert len(await _requests(app)) == 1


async def test_when_idle_after_now_keeps_the_update_going_now(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "now", True)
    again = await _press(app, "when_idle", True)
    assert again.status_code == 202
    assert (await _request(app)).mode == "now"
    assert len(await _requests(app)) == 1


async def test_a_double_click_or_two_tabs_make_one_update(app) -> None:  # type: ignore[no-untyped-def]
    first, second = await asyncio.gather(
        _press(app, "now", False), _press(app, "now", False)
    )
    assert (first.status_code, second.status_code) == (202, 202)
    assert len(await _requests(app)) == 1


async def test_a_forged_seen_busy_with_nothing_running_stops_nothing(app) -> None:  # type: ignore[no-untyped-def]
    """C6b: a force from the busy dialog with nothing running goes straight to
    restarting with no interrupted marks, and a turn that starts after it is
    waited for, never cut (nobody was warned of it)."""
    pressed = await _press(app, "now", True)
    assert pressed.status_code == 202
    request = await _request(app)
    assert (request.may_interrupt, request.forced_at) == (False, None)
    await _turn(app)  # starts after the press
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    assert app.posts.calls == []
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["running"]


async def test_a_force_with_nothing_running_goes_straight_to_restarting(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app, "now", True)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    assert app.posts.calls == []


async def test_five_updates_a_day_per_box_and_person(app) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    async with app.factory() as session:
        for index in range(DAILY_LIMIT):
            session.add(
                BoxUpdateRequest(
                    id=str(uuid.uuid4()),
                    machine_id=app.machine_id,
                    requested_by=app.owner.id,
                    mode="when_idle",
                    may_interrupt=False,
                    state="failed",
                    phase="forward",
                    target_image=f"sha256:{NEW_SHORT}",
                    started_at=now - timedelta(hours=index + 1),
                    finished_at=now - timedelta(hours=index + 1),
                    updated_at=now,
                    error="update_failed",
                )
            )
        await session.commit()
    refused = await _press(app)
    assert refused.status_code == 429
    assert refused.json()["code"] == "daily_limit"
    assert refused.json()["detail"] == (
        "You've updated this cloud device 5 times today. Try again tomorrow."
    )


async def test_too_many_updates_at_once_across_the_server(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(box_update_now, "IN_FLIGHT_LIMIT", 0)
    refused = await _press(app)
    assert refused.status_code == 429
    assert refused.json()["code"] == "busy"


async def test_too_many_presses_a_minute(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(box_update_now, "PRESSES_PER_MINUTE", 2)
    await _turn(app)
    assert (await _press(app, "when_idle", True)).status_code == 202
    assert (await _press(app, "when_idle", True)).status_code == 202
    refused = await _press(app, "when_idle", True)
    assert refused.status_code == 429
    assert refused.json()["code"] == "limit"


async def test_a_waiting_update_fails_plainly_once_the_rollout_pauses(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    await _operator(app, blocked=("paused",))
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "not_available")
    assert (await _version(app))["update"] == {
        "target": "0.3.0",
        "mode": "when_idle",
        "state": "failed",
        "started_at": request.started_at.isoformat(),
        "wait_until": None,
        "error": "not_available",
        "downgraded": False,
        "late_reply": False,
        "was_asleep": False,
    }


async def test_a_waiting_update_waits_for_an_operator_not_heard_from_lately(
    app,
) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    # Not heard from in the last minute: the box isn't put to sleep for it.
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=2))
    request = await _request(app)
    assert request.state == "waiting"
    assert (await _machine(app)).desired_state == "running"
    await _sweep(app)
    assert (await _request(app)).state == "restarting"


async def test_an_operator_quiet_for_two_hours_ends_the_request(app) -> None:  # type: ignore[no-untyped-def]
    """Never left waiting for good: 2 hours after the press it ends, nothing
    changed, whether or not anything was busy."""
    await _press(app)
    await _sweep(app, datetime.now(UTC) + timedelta(hours=2, minutes=1))
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "not_available")
    assert (await _machine(app)).desired_state == "running"


async def test_a_box_paused_mid_wait_is_left_alone(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    await _box(app, desired_state="stopped", stop_reason="paused")
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "stopped")
    assert (await _machine(app)).stop_reason == "paused"


# ── asleep, and a wake mid-move ─────────────────────────────────────────────


async def test_an_asleep_box_moves_without_waking(app) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    assert (await _press(app)).status_code == 202
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.was_asleep) == ("restarting", True)
    await _sweep(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "ready_on_wake"
    machine = await _machine(app)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
    # Until it wakes: ready, it wakes on the new version, nothing to press.
    version = await _version(app)
    assert (version["target"], version["update_available"], version["can_update"]) == (
        "0.3.0",
        False,
        False,
    )
    assert (version["update"]["state"], version["update"]["was_asleep"]) == (
        "ready_on_wake",
        True,
    )


async def test_a_message_mid_move_is_held_then_the_box_wakes_on_the_new_image(
    app,
) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)  # the action is written
    async with app.factory() as session:
        await wake_controller_machine(
            session, app.controller_id, datetime.now(UTC), "message"
        )
        await session.commit()
    assert (
        await _machine(app)
    ).desired_state == "stopped"  # held, not woken on the old image
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    assert (await _machine(app)).desired_state == "running"


async def test_a_wake_held_past_its_limit_goes_through_and_the_update_fails(
    app,
) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    async with app.factory() as session:
        await wake_controller_machine(
            session, app.controller_id, datetime.now(UTC), "message"
        )
        await session.commit()
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=3))
    # The message goes through; where the box is is said once it's seen.
    assert (await _request(app)).state == "starting"
    assert (await _machine(app)).desired_state == "running"
    claimed = await _claim(app)
    assert claimed.status_code == 204  # its action is no longer handed out
    await _box(
        app,
        image=OLD,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(minutes=4),
    )
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=4))
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "update_failed")


async def test_a_box_the_rollout_moves_while_it_sleeps_for_the_press_is_done(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """Found on a local cluster: pressed as the update came out, the box was
    put to sleep, and the automatic rollout moved it and Core woke it on the
    new version before the press's own move was handed out. That's the
    version pressed for: checked as it starts, never a failed update."""
    await _press(app)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    assert (await _machine(app)).desired_state == "stopped"
    # Moved by the rollout and woken, before it was seen asleep for the press.
    await _box(
        app, image=NEW, desired_state="running", stop_reason=None, state="provisioning"
    )
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("done", None)


# ── failure ─────────────────────────────────────────────────────────────────


async def test_a_move_the_operator_refuses_leaves_the_box_where_it_was(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app, "failed", "update_box_awake")
    await _sweep(app)
    # Woken and seen where it runs before anyone is told "still on 0.2.9".
    assert (await _request(app)).state == "starting"
    assert (await _machine(app)).desired_state == "running"
    await _box(
        app,
        image=OLD,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "update_failed")
    version = await _version(app)
    assert version["update"]["state"] == "failed"
    assert version["can_update"] is True  # Try again


async def test_a_box_that_doesnt_start_on_the_new_image_is_moved_back(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    request = await _request(app)
    assert (request.state, request.phase) == ("restarting", "back")
    assert (await _machine(app)).desired_state == "stopped"
    await _to_action(app)
    back = await _moved(app)
    assert back["direction"] == "back"
    assert back["image_digest"] == OLD
    await _sweep(app)
    # Woken on its old image: not said to be back until it is seen running.
    request = await _request(app)
    assert (request.state, request.phase) == ("starting", "back")
    assert (await _machine(app)).desired_state == "running"
    await _box(
        app,
        image=OLD,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "start_failed")
    assert (await _presses(app))[-1]["outcome"] == "failed"
    # This version didn't start here: Update now is hidden and a press is
    # refused while it is the target; a newer one offers it again.
    version = await _version(app)
    assert (version["held_back"], version["can_update"]) == (True, False)
    refused = await _press(app)
    assert (refused.status_code, refused.json()["code"]) == (409, "held_back")
    assert refused.json()["detail"] == (
        "This version didn't start on your cloud device, so it's staying on 0.2.9. "
        "It will update once a fixed version is out."
    )
    assert len(await _requests(app)) == 1
    await _newer(app)
    version = await _version(app)
    assert (version["held_back"], version["can_update"]) == (False, True)
    assert (await _press(app)).status_code == 202
    assert len(await _requests(app)) == 2


async def test_a_box_that_never_falls_asleep_is_woken_and_failed(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=11))
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "update_failed")
    assert (await _machine(app)).desired_state == "running"


async def test_an_operator_that_never_answers_is_seen_where_the_box_runs(app) -> None:  # type: ignore[no-untyped-def]
    """An unanswered move may have happened all the same: the box is woken
    and the update says only what it then runs."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    later = datetime.now(UTC) + timedelta(minutes=6)
    await _sweep(app, later)
    assert (await _request(app)).state == "starting"
    assert (await _machine(app)).desired_state == "running"
    await _box(app, image=OLD, state="ready", reported_at=later + timedelta(seconds=1))
    await _sweep(app, later + timedelta(seconds=2))
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "update_failed")


async def test_a_move_answered_too_late_but_made_is_done(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    later = datetime.now(UTC) + timedelta(minutes=6)
    await _sweep(app, later)
    await _box(app, image=NEW, state="ready", reported_at=later + timedelta(seconds=1))
    await _sweep(app, later + timedelta(seconds=2))
    assert (await _request(app)).state == "done"


async def test_an_asleep_box_whose_move_goes_unanswered_claims_no_version(app) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=6))
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "move_unconfirmed")
    assert (await _machine(app)).desired_state == "stopped"  # never woken for it


async def test_a_target_that_goes_back_to_what_the_box_runs_finishes_it(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    async with app.factory() as session:
        report = await box_update_now.operator(session)
        assert report is not None
        report.rollout = {**(report.rollout or {}), "image": "b" * 12}
        await session.commit()
    await _sweep(app)
    assert (await _request(app)).state == "done"


# ── the operator's side ─────────────────────────────────────────────────────


async def test_an_operator_from_before_is_never_handed_an_update(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    old = await app.client.post("/hosted-provisioner/claim", headers=_bearer())
    assert old.status_code == 204
    without = await _claim(app, capabilities=("box_keyed_names", "pool", "bind"))
    assert without.status_code == 204


async def test_a_result_with_another_token_or_namespace_is_refused(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    claimed = (await _claim(app)).json()
    wrong_token = await _report(app, {**claimed, "claim_token": "not-the-token"})
    assert wrong_token.status_code == 409
    wrong_ns = await _report(
        app, {**claimed, "namespace": "agents-box-k1-0000000000000000"}
    )
    assert wrong_ns.status_code == 422
    unknown_step = await _report(app, claimed, "failed", "made_up")
    assert unknown_step.status_code == 422
    assert (await _report(app, claimed)).status_code == 204
    assert (await _report(app, claimed)).status_code == 409  # answered once


async def test_the_claim_report_keeps_the_press_word_and_names(app) -> None:  # type: ignore[no-untyped-def]
    reported = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "capabilities": ["update"],
            "rollout": {
                "image": NEW_SHORT,
                "stage": "rest",
                "boxes": {},
                "blocked": [],
            },
            "rollout_canaries_passed": True,
            "rollout_canaries_configured": True,
            "image_names": {NEW: "0.3.0"},
        },
    )
    assert reported.status_code == 204, reported.text
    version = await _version(app)
    assert (version["target"], version["current"], version["update_available"]) == (
        "0.3.0",
        None,
        True,
    )
    # No canaries configured: offered, as the operator says it takes a press.
    await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "capabilities": ["update"],
            "rollout": {
                "image": NEW_SHORT,
                "stage": "rest",
                "boxes": {},
                "blocked": [],
            },
            "rollout_canaries_passed": True,
            "rollout_canaries_configured": False,
            "image_names": {NEW: "0.3.0"},
        },
    )
    assert (await _version(app))["update_available"] is True
    # An operator from before with no canaries configured says it takes no
    # press: nothing is offered.
    await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "capabilities": ["update"],
            "rollout": {
                "image": NEW_SHORT,
                "stage": "rest",
                "boxes": {},
                "blocked": [],
            },
            "rollout_canaries_passed": False,
            "rollout_canaries_configured": False,
            "image_names": {NEW: "0.3.0"},
        },
    )
    assert (await _version(app))["update_available"] is False
    refused = await _press(app, "now", False)
    assert refused.json()["code"] == "not_available"
    # An operator from before sends neither: nothing is offered.
    await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "rollout": {"image": NEW_SHORT, "stage": "rest", "boxes": {}, "blocked": []}
        },
    )
    assert (await _version(app))["update_available"] is False
    bad = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={"image_names": {"not-a-digest": "0.3.0"}},
    )
    assert bad.status_code == 422


async def test_a_v1_machine_shows_no_version_and_cannot_be_updated(app) -> None:  # type: ignore[no-untyped-def]
    await _box(app, backend="vm", tenant_id=None)
    listed = await app.client.get("/hosted-machines")
    (machine,) = listed.json()["machines"]
    assert "version" not in machine
    refused = await _press(app)
    assert (refused.status_code, refused.json()["code"]) == (404, "not_found")


# ── decisions of 15 Dec ─────────────────────────────────────────────────────

NEWER = "sha256:" + "c" * 64
NEWER_SHORT = "c" * 12


async def _newer(app, **rollout) -> None:  # type: ignore[no-untyped-def]
    """The operator now targets NEWER (named 0.4.0)."""
    await _operator(app, names={NEWER: "0.4.0", NEW: "0.3.0", OLD: "0.2.9"}, **rollout)
    async with app.factory() as session:
        report = await box_update_now.operator(session)
        assert report is not None
        report.rollout = {**(report.rollout or {}), "image": NEWER_SHORT}
        await session.commit()


async def test_a_newer_version_while_waiting_moves_the_request_to_it(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    await _newer(app)
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.target_image, request.mode) == (
        "waiting",
        f"sha256:{NEWER_SHORT}",
        "when_idle",
    )
    assert (await _version(app))["target"] == "0.4.0"
    assert len(await _requests(app)) == 1


async def test_a_newer_version_while_waiting_keeps_a_force(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "now", True)
    await _newer(app)
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.target_image, request.may_interrupt) == (
        "restarting",
        f"sha256:{NEWER_SHORT}",
        True,
    )


async def test_a_newer_version_still_on_its_canaries_ends_the_request(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    await _newer(app, canaries_passed=False, blocked=("waiting_on_canaries",))
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "newer_testing")
    assert (await _version(app))["update"]["error"] == "newer_testing"


async def test_a_newer_version_once_restarting_finishes_on_the_one_pressed(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    await _newer(app)
    await _to_action(app)
    claimed = await _moved(app)
    assert claimed["target_image"] == f"sha256:{NEW_SHORT}"
    await _sweep(app)
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"
    await _newer(app)  # the claims above reported the operator's target too
    version = await _version(app)
    # Then the newer one is offered as usual.
    assert (version["current"], version["target"], version["update_available"]) == (
        "0.3.0",
        "0.4.0",
        True,
    )


async def test_still_busy_two_hours_after_the_press_ends_without_forcing(app) -> None:  # type: ignore[no-untyped-def]
    later = datetime.now(UTC) + timedelta(hours=2, minutes=1)
    await _turn(app, at=later + timedelta(minutes=1))
    await _press(app, "when_idle", True)
    await _sweep(app, datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=1))
    await _press(app, "when_idle", True, keep_waiting=True)
    await _sweep(app, later)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "stayed_busy")
    assert (await _machine(app)).desired_state == "running"
    assert app.posts.calls == []
    # Try again counts as a new press.
    await _turn(app)
    again = await _press(app, "when_idle", True)
    assert again.status_code == 202
    assert len(await _requests(app)) == 2


async def test_a_box_that_cant_be_moved_back_never_claims_its_old_version(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    assert (await _request(app)).phase == "back"
    await _to_action(app)
    await _moved(app, "failed", "update_image_not_allowed")
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "rollback_failed")


async def test_a_press_for_a_version_no_longer_offered_is_refused(app) -> None:  # type: ignore[no-untyped-def]
    refused = await _press(app, "now", False, target="0.2.0")
    assert refused.status_code == 409
    assert refused.json()["code"] == "target_changed"
    assert await _requests(app) == []
    assert (await _press(app, "now", False, target="0.3.0")).status_code == 202


async def test_switching_choices_never_counts_toward_the_daily_limit(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app, at=datetime.now(UTC) + WAIT_FOR_IDLE + timedelta(minutes=2))
    await _press(app, "when_idle", True)
    for _ in range(DAILY_LIMIT + 1):
        kept = await _press(app, "when_idle", True, keep_waiting=True)
        assert kept.status_code == 202, kept.text
    assert len(await _requests(app)) == 1


async def test_an_admin_sees_the_version_on_the_device_list_but_no_button(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        workspace = await workspace_on(session, app.machine_id)
        assert machine is not None and workspace is not None
        views = await box_update_now.version_views(
            session,
            {app.controller_id: (machine, workspace)},
            app.admin.id,
            datetime.now(UTC),
        )
    view = views[app.controller_id]
    assert (view["current"], view["target"], view["update_available"]) == (
        "0.2.9",
        "0.3.0",
        True,
    )
    assert view["can_update"] is False
    # Only the version fields: never its agents' business or an update under way.
    assert (view["busy_agents"], view["update"]) == (0, None)


async def test_a_box_moved_back_that_doesnt_start_either_is_rollback_failed(
    app,
) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).phase == "back"
    await _box(app, state="error", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "rollback_failed")


async def _open_alerts(app) -> set[str]:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        return {alert.condition.value for alert in await box_update_now_alerts(session)}


async def test_a_box_moved_back_or_stuck_raises_the_teams_alert(app) -> None:  # type: ignore[no-untyped-def]
    """The card's "we've been alerted" is true: start_failed and
    rollback_failed each raise an alert naming only the box's keyed id, and a
    later update that finishes clears it."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _box(app, state="error", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app)
    assert (await _request(app)).error == "rollback_failed"
    assert await _open_alerts(app) == {"box_update_stuck"}
    async with app.factory() as session:
        (alert,) = await box_update_now_alerts(session)
    assert alert.target_id == box_keyed_id_at(KEY, app.machine_id, 0)

    # A later update that finishes clears it.
    await _box(app, image=OLD, state="ready", desired_state="running")
    assert (await _press(app)).status_code == 202
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"
    assert await _open_alerts(app) == set()


async def test_now_leaves_a_days_old_running_turn_alone(app) -> None:  # type: ignore[no-untyped-def]
    """A turn left `running` for longer than `TURN_STALE` is a dead host's:
    it isn't counted busy and gets no interrupted mark or line."""
    await _turn(app, at=datetime.now(UTC) - timedelta(days=2))
    assert (await _version(app))["busy_agents"] == 0
    pressed = await _press(app, "now", True)
    assert pressed.status_code == 202
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["running"]
    assert app.posts.calls == []


async def test_an_update_action_is_handed_out_before_new_boxes(
    app, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A burst of new boxes can't starve an owner's update into its hold and
    limit: the claim hands out the update first, and asks for no provision."""
    asked: list[str] = []

    async def no_provision(*args, **kwargs):  # type: ignore[no-untyped-def]
        asked.append("provision")
        return None

    monkeypatch.setattr(hosted_provisioner, "claim_provision", no_provision)
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    claimed = await _claim(app)
    assert claimed.status_code == 200 and claimed.json()["kind"] == "update"
    assert asked == []


async def test_an_owner_is_emailed_once_when_their_update_doesnt_finish(app) -> None:  # type: ignore[no-untyped-def]
    later = datetime.now(UTC) + timedelta(hours=2, minutes=1)
    await _turn(app, at=later + timedelta(minutes=1))
    await _press(app, "when_idle", True)
    await _sweep(app, later)
    await _sweep(app, later + timedelta(minutes=1))
    (notice,) = app.notices.calls
    assert notice == {
        "owner_id": app.owner.id,
        "tenant_id": TENANT_ZERO_ID,
        "error": "stayed_busy",
        "was_asleep": False,
        "version": "0.2.9",
    }


async def test_a_finished_update_sends_no_email(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"
    assert app.notices.calls == []


@pytest.mark.parametrize(
    ("error", "was_asleep", "says"),
    [
        ("start_failed", False, "is back on 0.3.0 and your agents are running"),
        ("update_failed", True, "still on 0.3.0 and wakes on it next time"),
        ("not_available", False, "didn't start. Nothing changed"),
        ("rollback_failed", False, "We've been alerted"),
        ("stayed_busy", False, "stayed busy for 2 hours"),
        ("newer_testing", False, "still being tested"),
    ],
)
def test_the_email_says_what_the_card_says(error, was_asleep, says) -> None:  # type: ignore[no-untyped-def]
    text = update_now_ended_text(error, was_asleep, "0.3.0", "Acme")
    assert says in text and "Acme" in text
    if error != "start_failed":
        assert "back on" not in text
    if error == "rollback_failed":
        assert "0.3.0" not in text


@pytest.mark.parametrize(
    ("error", "was_asleep", "says"),
    [
        (
            "start_failed",
            False,
            "is back on its previous version and your agents are running",
        ),
        ("update_failed", True, "still on the same version and wakes on it next time"),
        ("update_failed", False, "still on the same version."),
    ],
)
def test_the_email_names_no_version_switch_has_no_name_for(
    error, was_asleep, says
) -> None:  # type: ignore[no-untyped-def]
    text = update_now_ended_text(error, was_asleep, None, "Acme")
    assert says in text
    assert "older version" not in text


def test_a_held_back_refusal_names_no_version_switch_has_no_name_for() -> None:
    assert "staying on its current version." in held_back_text({}, None)
    assert "staying on its current version." in held_back_text({}, "sha256:abc")
    assert "staying on 0.3.0." in held_back_text({"sha256:abc": "0.3.0"}, "sha256:abc")


async def test_a_turn_that_starts_after_the_force_is_waited_for_not_cut(app) -> None:  # type: ignore[no-untyped-def]
    """Read under the lock, right before the box is put to sleep: a turn
    nobody was warned of (it started after the person chose Update now) is
    waited for; the warned one isn't cut until then either."""
    await _turn(app, at=datetime.now(UTC) - timedelta(seconds=30))
    await _press(app, "now", True)
    await _turn(app, at=datetime.now(UTC) + timedelta(seconds=5))
    await _sweep(app, datetime.now(UTC) + timedelta(seconds=10))
    request = await _request(app)
    assert request.state == "waiting"
    assert (await _machine(app)).desired_state == "running"
    assert app.posts.calls == []


async def test_stopping_replies_runs_as_the_app_role(rls_harness, app) -> None:  # type: ignore[no-untyped-def]
    """The sweep's step, marks included, under row-level security as the
    role Core serves requests as."""
    async with app.factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="r",
            description="",
        )
        session.add(room)
        await session.commit()
        room_id = room.id
    await _turn(app, room_id=room_id)
    await _press(app, "now", True)
    await sweep_update_requests(
        rls_harness.restricted, app.posts, app.notices, KEY, datetime.now(UTC)
    )
    assert (await _request(app)).state == "restarting"
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["interrupted"]
    assert len(app.posts.calls) == 1


async def test_a_box_in_another_workspace_is_not_there(app) -> None:  # type: ignore[no-untyped-def]
    """Criteria 3 and 5: another workspace's box answers 404 before any lock
    or audit, and nothing is recorded."""
    other = str(uuid.uuid4())
    async with app.factory() as session:
        session.add(Tenant(id=other, slug=f"other-{other[:8]}", name="Other"))
        await session.commit()
    await _box(app, tenant_id=other)
    refused = await _press(app)
    assert (refused.status_code, refused.json()["code"]) == (404, "not_found")
    assert await _requests(app) == []
    assert await _presses(app) == []


async def test_no_session_is_refused(app) -> None:  # type: ignore[no-untyped-def]
    app.viewer["user"] = None
    refused = await _press(app)
    assert refused.status_code == 401
    assert await _requests(app) == []


async def test_presses_past_the_minute_limit_are_refused_before_the_owner_check(
    app, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """S3: the per-minute limit comes first, so nobody can spam locks or
    audit rows; someone else's presses are refused as not there, unrecorded."""
    monkeypatch.setattr(box_update_now, "PRESSES_PER_MINUTE", 1)
    await _turn(app)
    assert (await _press(app, "when_idle", True)).status_code == 202
    again = await _press(app, "when_idle", True)
    assert (again.status_code, again.json()["code"]) == (429, "limit")
    app.viewer["user"] = app.admin
    for _ in range(3):
        refused = await _press(app)
        assert refused.status_code == 404
    assert [p["actor"] for p in await _presses(app)] == [app.owner.id]


async def test_another_persons_device_is_untouched(app) -> None:  # type: ignore[no-untyped-def]
    """Criterion 15: one owner's update never moves another person's box."""
    async with app.factory() as session:
        theirs = await seed_machine(
            session,
            owner_id=app.admin.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        await session.commit()
        theirs_id = theirs.id
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    claimed = await _moved(app)
    assert claimed["machine_id"] == app.machine_id
    async with app.factory() as session:
        untouched = await session.get(CloudMachine, theirs_id)
        assert untouched is not None
        assert (untouched.desired_state, untouched.state) == ("running", "ready")


async def test_a_core_restart_mid_move_carries_on(app) -> None:  # type: ignore[no-untyped-def]
    """Criterion 20: every step is on the request's row, so a Core that
    restarts mid-move picks it up where it was: nothing is held in memory."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    claimed = (await _claim(app)).json()
    # ...Core restarts here: a new process, the same rows...
    assert (await _report(app, claimed)).status_code == 204
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _box(
        app,
        image=NEW,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"


async def test_the_daily_limit_is_a_rolling_24_hours(app) -> None:  # type: ignore[no-untyped-def]
    """Criterion 24: a press 24 hours and a second ago no longer counts."""
    now = datetime.now(UTC)
    async with app.factory() as session:
        for index in range(DAILY_LIMIT):
            started = now - (
                timedelta(hours=24, seconds=1) if index == 0 else timedelta(hours=index)
            )
            session.add(
                BoxUpdateRequest(
                    id=str(uuid.uuid4()),
                    machine_id=app.machine_id,
                    requested_by=app.owner.id,
                    mode="when_idle",
                    may_interrupt=False,
                    state="failed",
                    phase="forward",
                    target_image=f"sha256:{NEW_SHORT}",
                    started_at=started,
                    finished_at=started,
                    updated_at=started,
                    error="update_failed",
                )
            )
        await session.commit()
    assert (await _press(app)).status_code == 202
    sixth = await _press(app)  # the one just made counts: 5 in the window now
    assert sixth.status_code == 202  # ...but it's the same request, under way


async def test_a_cross_site_press_is_refused_by_the_origin_check() -> None:
    """Criterion 26, against the app production builds (`create_gateway_app`),
    so it fails if the gateway ever stops applying the Origin check: a
    cookie press from another site is refused by Origin and by Referer."""
    gateway = _gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway),
        base_url="https://switch.example.com",
    ) as client:
        path = "/hosted-machines/m1/update"
        body = {"mode": "now", "seen_busy": False}
        cookie = {"Cookie": "switch_auth=a-session"}
        foreign = await client.post(
            path, json=body, headers={**cookie, "Origin": "https://evil.example"}
        )
        assert foreign.status_code == 403
        by_referer = await client.post(
            path, json=body, headers={**cookie, "Referer": "https://evil.example/page"}
        )
        assert by_referer.status_code == 403
        # Neither header: today's documented pass (Switch Console's main
        # process sends neither), so it gets past the check to the route's own
        # answer. When the rule moves to requiring `X-Switch-Client`
        # (`origin_check.refusal_rule`), this flips to a 403.
        neither = await client.post(path, json=body, headers=cookie)
        assert neither.status_code != 403


async def test_one_report_of_the_rollout_closed_never_ends_a_waiting_update(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """A report saying canaries unproven (a flaky pass) doesn't end a waiting
    request; only closed for 10 minutes does, or an explicit pause or stop."""
    await _turn(app)
    await _press(app, "when_idle", True)
    await _operator(app, canaries_passed=False)
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    await _operator(app)  # the next pass completes: open again
    await _sweep(app, datetime.now(UTC) + timedelta(minutes=1))
    request = await _request(app)
    assert (request.state, request.closed_since) == ("waiting", None)
    await _operator(app, canaries_passed=False)
    await _sweep(app)
    assert (await _request(app)).closed_since is not None
    async with app.factory() as session:
        row = await session.get(BoxUpdateRequest, (await _request(app)).id)
        assert row is not None
        row.closed_since = datetime.now(UTC) - timedelta(minutes=11)
        await session.commit()
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "not_available")


async def test_an_explicit_pause_ends_a_waiting_update_at_once(app) -> None:  # type: ignore[no-untyped-def]
    await _turn(app)
    await _press(app, "when_idle", True)
    await _operator(app, blocked=("paused",))
    await _sweep(app)
    assert (await _request(app)).error == "not_available"


async def _turn_row(app, *, at: datetime) -> str:  # type: ignore[no-untyped-def]
    """A turn last written `at`, its id returned."""
    turn_id = f"t-{uuid.uuid4().hex[:6]}"
    async with app.factory() as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=app.agent_id,
                session_id="s1",
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="",
                text="",
                command_id="cmd-1",
                room_id=None,
                thread_id="sw_ask",
                message_id="sw_ask",
                occurred_at=at,
                updated_at=at,
            )
        )
        await session.commit()
    return turn_id


async def test_a_long_reply_with_a_fresh_step_is_busy(app) -> None:  # type: ignore[no-untyped-def]
    """The turn's own row is 31 minutes old, but a tool step moved just now:
    the reply is still running, so it is busy and isn't cut by an idle press."""
    old = datetime.now(UTC) - timedelta(minutes=31)
    turn_id = await _turn_row(app, at=old)
    async with app.factory() as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=app.agent_id,
                session_id="s1",
                turn_id=turn_id,
                item_id="tool-1",
                kind="tool-activity",
                revision=3,
                status="running",
                title="Bash",
                text="",
                occurred_at=old,
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    assert (await _version(app))["busy_agents"] == 1
    await _press(app, "now", False)
    await _sweep(app)
    assert (await _request(app)).state == "waiting"


async def test_a_reply_waiting_on_an_approval_is_busy(app) -> None:  # type: ignore[no-untyped-def]
    turn_id = await _turn_row(app, at=datetime.now(UTC) - timedelta(hours=1))
    async with app.factory() as session:
        session.add(
            ApprovalRequest(
                tenant_id=TENANT_ZERO_ID,
                agent_id=app.agent_id,
                session_id="s1",
                request_id="r1",
                turn_id=turn_id,
                kind="approval",
                title="Run it?",
                options=[],
                questions=[],
                state="open",
            )
        )
        await session.commit()
    assert (await _version(app))["busy_agents"] == 1


async def test_an_asleep_box_moved_is_checked_when_it_next_wakes(app) -> None:  # type: ignore[no-untyped-def]
    """Moved while asleep, it stays open, ready on wake; when it wakes and
    doesn't start on the new version, it's moved back as an awake one is."""
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    await _moved(app)
    await _sweep(app)
    request = await _request(app)
    assert request.state == "ready_on_wake"
    assert (await _version(app))["update"]["state"] == "ready_on_wake"
    # Days later, a message wakes it.
    await _box(app, desired_state="running", stop_reason=None, state="provisioning")
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _box(app, state="error", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.phase) == ("restarting", "back")


async def test_pressing_again_from_the_busy_dialog_covers_replies_that_started_since(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """In a busy room new replies keep starting: a second press from a dialog
    that showed agents busy moves `forced_at` to now, so those may be
    stopped too, and the card says plainly what it's waiting for meanwhile."""
    await _turn(app, at=datetime.now(UTC) - timedelta(seconds=30))
    await _press(app, "now", True)
    await asyncio.sleep(0.01)
    await _turn(app)  # started after the press
    await _sweep(app)
    assert (await _request(app)).state == "waiting"
    assert (await _version(app))["update"]["late_reply"] is True
    await asyncio.sleep(0.01)
    again = await _press(app, "now", True)
    assert again.status_code == 202
    await _sweep(app)
    assert (await _request(app)).state == "restarting"


async def test_a_newer_rollout_target_after_an_asleep_move_is_left_to_the_rollout(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """Ready on wake for days, the rollout moves the asleep box on to a newer
    target: on wake it runs that, and the request is done, never moved back,
    paged or emailed."""
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "ready_on_wake"
    await _newer(app)
    await _box(
        app,
        image=NEWER,
        desired_state="running",
        stop_reason=None,
        state="provisioning",
    )
    await _sweep(app)
    await _box(app, state="ready", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    request = await _request(app)
    assert (request.state, request.phase) == ("done", "forward")
    assert app.notices.calls == []
    assert await _open_alerts(app) == set()
    # And its owner can press again when there's something newer.
    async with app.factory() as session:
        report = await box_update_now.operator(session)
        assert report is not None
        report.rollout = {**(report.rollout or {}), "image": "d" * 12}
        report.seen_at = datetime.now(UTC)
        await session.commit()
    assert (await _version(app))["can_update"] is True
    assert (await _press(app)).status_code == 202


async def test_ready_on_wake_closes_quietly_after_30_days(app) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "ready_on_wake"
    await _sweep(app, datetime.now(UTC) + timedelta(days=30, minutes=1))
    request = await _request(app)
    assert request.state == "done"
    assert app.notices.calls == []
    assert await _open_alerts(app) == set()


async def test_a_box_starting_on_a_newer_rollout_target_is_done(app) -> None:  # type: ignore[no-untyped-def]
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _newer(app)
    await _box(
        app,
        image=NEWER,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).state == "done"


async def test_stopping_a_turn_closes_its_open_approval(app) -> None:  # type: ignore[no-untyped-def]
    """A turn stopped for the update while it waited on a person: its
    approval card is closed with it, in the same transaction."""
    turn_id = await _turn_row(app, at=datetime.now(UTC) - timedelta(minutes=5))
    async with app.factory() as session:
        session.add(
            ApprovalRequest(
                tenant_id=TENANT_ZERO_ID,
                agent_id=app.agent_id,
                session_id="s1",
                request_id="r1",
                turn_id=turn_id,
                kind="approval",
                title="Run it?",
                options=[],
                questions=[],
                state="open",
            )
        )
        await session.commit()
    await _press(app, "now", True)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    async with app.factory() as session:
        state = await session.scalar(
            select(ApprovalRequest.state).where(ApprovalRequest.turn_id == turn_id)
        )
    assert state == "closed"


async def test_a_reply_that_starts_while_the_box_goes_to_sleep_is_explained(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """The known gap: a message reaches the box between Core asking it to
    sleep and it stopping, and a reply starts. Once the box is seen stopped
    that reply is marked interrupted and its room told, at once."""
    async with app.factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="r",
            description="",
        )
        session.add(room)
        await session.commit()
        room_id = room.id
    await _press(app)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    await asyncio.sleep(0.01)
    await _turn(app, room_id=room_id)  # started after Core asked it to sleep
    await _to_action(app)
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["interrupted"]
    (post,) = app.posts.calls
    assert post["body"] == UPDATE_NOTICE_TEXT


async def test_a_now_press_from_a_stale_tab_leaves_ready_on_wake_alone(app) -> None:  # type: ignore[no-untyped-def]
    await _box(app, desired_state="stopped", stop_reason="idle", state="stopped")
    await _press(app)
    await _sweep(app)
    await _sweep(app)
    await _moved(app)
    await _sweep(app)
    again = await _press(app, "now", True)
    assert again.status_code == 202
    assert (await _request(app)).state == "ready_on_wake"


async def test_back_on_the_old_version_needs_it_seen_ready(app) -> None:  # type: ignore[no-untyped-def]
    """Moved back, a box that never comes ready there but is put to sleep is
    not "back on 0.2.9": it ends rollback_failed once the start check runs
    out."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).phase == "back"
    await _box(
        app,
        image=OLD,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).error != "start_failed"
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=2))
    assert (await _request(app)).error == "rollback_failed"


async def test_a_box_serves_only_its_own_workspace(app) -> None:  # type: ignore[no-untyped-def]
    """A box serves only its own workspace (`hosted_machine_store.workspace_on`):
    another workspace's row left on it (an older box that served two) counts
    for nothing, in the busy count, the step's turns or the marks alike."""
    other = str(uuid.uuid4())
    async with app.factory() as session:
        session.add(Tenant(id=other, slug=f"other-{other[:8]}", name="Other"))
        await session.commit()
    with tenant_scope(other):
        async with app.factory() as session:
            row = MachineWorkspace(
                id=str(uuid.uuid4()),
                machine_id=app.machine_id,
                owner_id=app.owner.id,
                created_at=datetime.now(UTC),
            )
            session.add(row)
            await session.flush()
            controller = AgentController(owner_id=app.owner.id, name="old", kind="ec2")
            session.add(controller)
            await session.flush()
            row.controller_id = controller.id
            agent = await place_managed_agent(
                session,
                owner_id=app.owner.id,
                controller_id=controller.id,
                name="elsewhere",
            )
            now = datetime.now(UTC)
            session.add(
                AgentSessionActivityItem(
                    tenant_id=other,
                    agent_id=agent.agent_id,
                    session_id="s9",
                    turn_id="t9",
                    item_id="turn",
                    kind="turn",
                    revision=1,
                    status="running",
                    title="",
                    text="",
                    command_id="cmd-9",
                    occurred_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
    assert (await _version(app))["busy_agents"] == 0
    await _press(app, "now", True)
    await _sweep(app)
    assert (await _request(app)).state == "restarting"
    async with app.factory() as session:
        status = await session.scalar(
            select(AgentSessionActivityItem.status).where(
                AgentSessionActivityItem.turn_id == "t9"
            )
        )
    assert status == "running"


async def test_a_move_that_didnt_happen_raises_a_warning_alert(app) -> None:  # type: ignore[no-untyped-def]
    """update_failed and move_unconfirmed reach the team too (A19, a
    warning: the device is fine, the move just didn't happen)."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app, "failed", "update_box_awake")
    await _sweep(app)
    await _box(
        app,
        image=OLD,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    assert (await _request(app)).error == "update_failed"
    assert await _open_alerts(app) == {"box_update_not_moved"}


async def test_a_failed_update_is_counted_by_its_reason(app) -> None:  # type: ignore[no-untyped-def]
    registry = MetricsRegistry()
    install(registry)
    try:
        await _turn(app, at=datetime.now(UTC) + timedelta(hours=2, minutes=2))
        await _press(app, "when_idle", True)
        await _sweep(app, datetime.now(UTC) + timedelta(hours=2, minutes=1))
        points = [
            dict(point.attributes)
            for payload in registry.collect()
            if payload.name == "switch.hosted.update_now"
            for point in payload.numbers
        ]
    finally:
        uninstall()
    assert {"result": "failed", "reason": "stayed_busy"} in points
    assert {"result": "accepted", "reason": "none"} in points


async def test_moving_back_marks_the_replies_it_cuts(app) -> None:  # type: ignore[no-untyped-def]
    """A box that came up on the new version but isn't seen ready in time is
    put to sleep to move it back: any reply it had started since its wake is
    marked interrupted and its room told."""
    async with app.factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="r",
            description="",
        )
        session.add(room)
        await session.commit()
        room_id = room.id
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await asyncio.sleep(0.01)
    await _turn(app, room_id=room_id)  # started on the new version
    await _box(app, state="error", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.phase) == ("restarting", "back")
    async with app.factory() as session:
        statuses = list(
            await session.scalars(
                select(AgentSessionActivityItem.status).where(
                    AgentSessionActivityItem.agent_id == app.agent_id
                )
            )
        )
    assert statuses == ["interrupted"]
    assert len(app.posts.calls) == 1


async def test_an_alert_that_fails_to_send_is_tried_again(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The alert is recorded as owed with the request's end, and a pass that
    can't raise it (a database blip after the commit) leaves it owed for the
    next pass."""
    real = box_update_now.apply_alert
    calls = {"n": 0}

    async def flaky(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("connection reset")
        return await real(*args, **kwargs)

    monkeypatch.setattr(box_update_now, "apply_alert", flaky)
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _sweep(app, datetime.now(UTC) + START_WITHIN + timedelta(minutes=1))
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    await _box(app, state="error", reported_at=datetime.now(UTC) + timedelta(seconds=1))
    await _sweep(app)
    assert (await _request(app)).error == "rollback_failed"
    assert await _open_alerts(app) == set()
    await _sweep(app)
    assert await _open_alerts(app) == {"box_update_stuck"}
    assert (await _request(app)).alert_due is None


async def test_a_box_in_error_on_the_new_version_is_moved_back(app) -> None:  # type: ignore[no-untyped-def]
    """Found on a local cluster: Core's own start timeout puts a box that
    can't start on the new image in `error`, and it stays there with no pod.
    It's moved back from there (no `stopped` ever comes), woken, seen ready
    on its old version, and the card says so for a day, alert and email
    included."""
    await _press(app)
    await _sweep(app)
    await _to_action(app)
    await _moved(app)
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _box(app, image=NEW, state="error")
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.phase) == ("restarting", "back")
    # Asleep again, but Core still says `error`: the move back goes ahead.
    await _sweep(app)
    assert (await _request(app)).action_id is not None
    back = await _moved(app)
    assert back["direction"] == "back"
    await _sweep(app)
    assert (await _request(app)).state == "starting"
    await _sweep(app)  # still `error` from before its wake: not a failure yet
    assert (await _request(app)).state == "starting"
    await _box(
        app,
        image=OLD,
        state="ready",
        reported_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    await _sweep(app)
    request = await _request(app)
    assert (request.state, request.error) == ("failed", "start_failed")
    assert await _open_alerts(app) == {"box_update_moved_back"}
    assert [n["error"] for n in app.notices.calls] == ["start_failed"]
    assert (await _version(app))["update"]["error"] == "start_failed"


async def test_a_failed_update_left_on_the_new_version_stays_on_the_card(app) -> None:  # type: ignore[no-untyped-def]
    """rollback_failed with the box still on the new image: the owner's card
    keeps saying so for a day, not `update: null`."""
    await test_a_box_moved_back_that_doesnt_start_either_is_rollback_failed(app)
    await _box(app, image=NEW, state="error")
    assert (await _version(app))["update"]["error"] == "rollback_failed"


async def test_boxes_a_press_moved_back_are_counted_for_the_dashboards(app) -> None:  # type: ignore[no-untyped-def]
    reported = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(),
        json={
            "capabilities": ["update"],
            "rollout": {
                "image": NEW_SHORT,
                "stage": "rest",
                "boxes": {},
                "blocked": [],
            },
            "rollout_canaries_passed": True,
            "rollout_canaries_configured": True,
            "rollout_press_held": 2,
        },
    )
    assert reported.status_code == 204, reported.text
    async with app.factory() as session:
        report = await box_update_now.operator(session)
    assert report is not None and (report.rollout or {})["press_held"] == 2
    readings = {
        reading.spec.name: reading.value
        for reading in rollout_readings(report.rollout)
        if reading.spec.name == "switch.hosted.rollout_press_held"
    }
    assert readings == {"switch.hosted.rollout_press_held": 2.0}


async def test_a_box_the_rollout_moved_back_is_not_offered_that_version_again(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """It never came ready on the target and was moved back (`box_rollback`):
    pressing would fail the same way, so it isn't offered until a new target."""
    await _operator(app)
    assert (await _version(app))["update_available"] is True
    await _box(app, rolled_back_target=NEW_SHORT)
    version = await _version(app)
    assert (version["update_available"], version["held_back"]) == (False, True)
    refused = await _press(app, "now", False)
    assert refused.json()["code"] == "held_back"
