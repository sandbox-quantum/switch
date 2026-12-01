"""10a: a person who takes their time setting up isn't stuck.

A box with no agents yet, claimed less than `hosted_onboarding_grace_hours`
ago, is onboarding: the sweep never retains or removes it, and an idle one
sleeps instead. Past the grace, today's rules (the cost cap). Start on a box
that was put away brings it back through `/ensure`'s claim. Creating an agent
on a box that is still getting ready is `machine_starting`, to retry, never
"never connected". QA's rows: slow, abandoned, guard, cap."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import update

from switch_core.db.models import CloudMachine, User
from switch_core.db.stores.hosted_machine_store import (
    note_onboarding_activity,
    workspace_on,
)
from switch_core.gateway.auth import get_current_user
from switch_core.management import reason_codes
from switch_core.management.placement import placement_refusal
from tests.switch_core.gateway.test_hosted_controller import (  # noqa: F401
    ControllerApp,
    _idle_ready,
    controller_app,
    enrolled,
    list_machines,
    machine_of,
    update_machine,
)

GRACE_HOURS = 24


async def _lifecycle(app: ControllerApp, action: str, revision: int):
    return await app.client.post(
        f"/hosted-machines/{app.machine_id}/lifecycle",
        json={"action": action, "revision": revision},
    )


async def _onboarding_box(
    app: ControllerApp, *, claimed_ago: timedelta, agents: int = 0
) -> None:
    """A ready box, idle past the idle stop, claimed `claimed_ago`, with
    `agents` on it; the grace setting on."""
    app.config.hosted_onboarding_grace_hours = GRACE_HOURS
    await _idle_ready(app, minutes=30, agents=agents)
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        claimed_at=datetime.now(UTC) - claimed_ago,
    )


# ── QA's rows ─────────────────────────────────────────────────────────────


async def test_slow_onboarding_sleeps_but_is_never_retained_inside_the_grace(
    controller_app,  # noqa: F811
):
    """Slow: idle for longer than idle plus retain, no agent yet, inside the
    grace. It sleeps (cheap, and Start or the next claim wakes it) and is
    never retained or deleted, however many sweeps pass."""
    app = controller_app
    await _onboarding_box(app, claimed_ago=timedelta(minutes=45))

    [item] = await list_machines(app.client)
    assert item["desired_state"] == "stopped"
    machine = await machine_of(app.factory, app.machine_id)
    assert (machine.stop_reason, machine.retain_until) == ("idle", None)

    # Asleep and still agentless: later sweeps leave it asleep, not retained.
    for _ in range(2):
        [item] = await list_machines(app.client)
        assert item["desired_state"] == "stopped"
    assert (await machine_of(app.factory, app.machine_id)).retain_until is None


async def test_the_cost_cap_past_the_grace_retains_as_today(controller_app):  # noqa: F811
    """Cap: an onboarding never finished can't keep a box. Past the grace an
    agentless idle box is retained, as before this change."""
    app = controller_app
    await _onboarding_box(app, claimed_ago=timedelta(hours=GRACE_HOURS, minutes=1))

    [item] = await list_machines(app.client)
    assert item["desired_state"] == "retained"
    assert (await machine_of(app.factory, app.machine_id)).retain_until is not None


async def test_an_asleep_box_past_the_grace_is_then_retained(controller_app):  # noqa: F811
    """Cap, from asleep: slept inside the grace, then the grace ends."""
    app = controller_app
    await _onboarding_box(app, claimed_ago=timedelta(minutes=45))
    await list_machines(app.client)  # sleeps
    await update_machine(
        app.factory,
        app.machine_id,
        claimed_at=datetime.now(UTC) - timedelta(hours=GRACE_HOURS, minutes=1),
    )
    [item] = await list_machines(app.client)
    assert item["desired_state"] == "retained"


async def test_a_box_with_agents_keeps_the_normal_idle_clock(controller_app):  # noqa: F811
    """Guard: the grace is for onboarding only. A box with an agent, however
    recently claimed, sleeps on the usual idle clock."""
    app = controller_app
    await _onboarding_box(app, claimed_ago=timedelta(minutes=5), agents=1)

    [item] = await list_machines(app.client)
    machine = await machine_of(app.factory, app.machine_id)
    assert (item["desired_state"], machine.stop_reason) == ("stopped", "idle")


async def test_a_box_never_claimed_since_the_change_keeps_today_s_rules(
    controller_app,  # noqa: F811
):
    """`claimed_at` null (every box running before this change): no grace."""
    app = controller_app
    await _onboarding_box(app, claimed_ago=timedelta(0))
    await update_machine(app.factory, app.machine_id, claimed_at=None)

    [item] = await list_machines(app.client)
    assert item["desired_state"] == "retained"


async def test_a_box_in_error_before_enrolling_is_not_removed_inside_the_grace(
    controller_app,  # noqa: F811
):
    """A never-enrolled box isn't deleted mid-onboarding: an errored box with
    no controller yet is left for Retry inside the grace."""
    app = controller_app
    app.config.hosted_onboarding_grace_hours = GRACE_HOURS
    app.config.hosted_idle_stop_minutes = 30
    now = datetime.now(UTC)
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="error",
        error_code="machine_connect_timeout",
        claimed_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )
    await list_machines(app.client)
    machine = await machine_of(app.factory, app.machine_id)
    # Its start given up on, it's stopped (never left running, unwatched),
    # but neither retained nor deleted: Retry still has it.
    assert machine.desired_state not in ("retained", "deleted")
    assert machine.retain_until is None


# ── Start brings back a box that was put away ─────────────────────────────


async def _retained_box(app: ControllerApp) -> None:
    await update_machine(
        app.factory,
        app.machine_id,
        backend="box",
        state="retained",
        desired_state="retained",
        retain_until=datetime.now(UTC) + timedelta(days=6),
        claimed_at=datetime.now(UTC) - timedelta(days=2),
    )


async def test_abandoned_then_start_brings_the_box_back_with_a_fresh_grace(
    controller_app,  # noqa: F811
):
    """Abandoned: they left, the box was put away, they come back and press
    Start. It's claimed again as `/ensure` would (running, nothing to fix by
    hand), and the grace starts again."""
    app = controller_app
    await _retained_box(app)

    started = await _lifecycle(app, "start", 1)

    assert started.status_code == 200, started.text
    assert started.json()["machine"]["desired_state"] == "running"
    machine = await machine_of(app.factory, app.machine_id)
    assert machine.retain_until is None
    assert machine.claimed_at is not None
    assert datetime.now(UTC) - machine.claimed_at < timedelta(minutes=1)


async def test_start_on_someone_else_s_put_away_box_is_refused(
    controller_app,  # noqa: F811
):
    app = controller_app
    await _retained_box(app)
    fastapi_app = app.client._transport.app
    fastapi_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="someone-else"
    )

    refused = await _lifecycle(app, "start", 1)

    assert refused.status_code == 404
    assert (await machine_of(app.factory, app.machine_id)).desired_state == "retained"


async def test_start_on_a_put_away_box_keeps_the_claim_s_refusals(
    controller_app,  # noqa: F811
):
    """The same gates as `/ensure`: a person a Switch operator paused gets
    no box back, whatever path asks."""
    app = controller_app
    await _retained_box(app)
    async with app.factory() as session:
        await session.execute(
            update(User)
            .where(User.id == app.owner_id)
            .values(hosted_paused_at=datetime.now(UTC))
        )
        await session.commit()

    refused = await _lifecycle(app, "start", 1)

    assert refused.status_code == 409
    assert (await machine_of(app.factory, app.machine_id)).desired_state == "retained"


async def test_a_v1_machine_put_away_still_refuses_start(controller_app):  # noqa: F811
    app = controller_app
    await _retained_box(app)
    await update_machine(app.factory, app.machine_id, backend="vm")

    assert (await _lifecycle(app, "start", 1)).status_code == 409


# ── Onboarding counts as activity ─────────────────────────────────────────


async def test_setting_up_an_agentless_box_moves_its_idle_clock(
    controller_app,  # noqa: F811
):
    """Onboarding counts as activity (`note_onboarding_activity`, called when
    a provider login is given or checked on the box): it moves an agentless
    box's idle clock, at most once a minute, and never a box with agents."""
    app = controller_app
    await enrolled(app, agents=0)
    old = datetime.now(UTC) - timedelta(minutes=25)
    await update_machine(
        app.factory, app.machine_id, backend="box", state="ready", active_at=old
    )
    now = datetime.now(UTC)
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        workspace = await workspace_on(session, app.machine_id)
        assert machine is not None and workspace is not None
        assert await note_onboarding_activity(session, machine, workspace, now)
        # Again within the minute: nothing written.
        assert not await note_onboarding_activity(
            session, machine, workspace, now + timedelta(seconds=10)
        )
        await session.commit()
    assert (await machine_of(app.factory, app.machine_id)).active_at == now


async def test_activity_on_a_box_with_agents_leaves_its_idle_clock(
    controller_app,  # noqa: F811
):
    app = controller_app
    await enrolled(app, agents=1)
    old = datetime.now(UTC) - timedelta(minutes=25)
    await update_machine(
        app.factory, app.machine_id, backend="box", state="ready", active_at=old
    )
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        workspace = await workspace_on(session, app.machine_id)
        assert machine is not None and workspace is not None
        assert not await note_onboarding_activity(
            session, machine, workspace, datetime.now(UTC)
        )
    assert (await machine_of(app.factory, app.machine_id)).active_at == old


# ── Creating an agent while the box gets ready ────────────────────────────


def _controller(status: dict | None) -> SimpleNamespace:
    return SimpleNamespace(
        revoked_at=None,
        status=status,
        last_seen_at=None if status is None else datetime.now(UTC),
        id="c1",
    )


class _NoLeases:
    def holder(self, *_args: object) -> None:
        return None


def test_a_box_getting_ready_is_machine_starting_not_never_connected(monkeypatch):
    from switch_core.management import placement

    monkeypatch.setattr(placement, "controller_state", lambda *_a: "unknown")
    refusal = placement_refusal(
        _controller(None),  # type: ignore[arg-type]
        "claude",
        leases=_NoLeases(),  # type: ignore[arg-type]
        now=datetime.now(UTC),
        interval_seconds=30,
        waking=True,
        box_starting=True,
    )
    assert refusal is not None and refusal[0] == reason_codes.MACHINE_STARTING
    # Anything else that has never connected says so, as before.
    refusal = placement_refusal(
        _controller(None),  # type: ignore[arg-type]
        "claude",
        leases=_NoLeases(),  # type: ignore[arg-type]
        now=datetime.now(UTC),
        interval_seconds=30,
        waking=False,
    )
    assert refusal is not None and refusal[0] == reason_codes.CONTROLLER_OFFLINE


def test_a_box_waking_from_sleep_is_judged_by_its_last_report(monkeypatch):
    """Only a controller that has never reported is `machine_starting`: a
    box waking with a report on file is judged by it, as before."""
    from switch_core.management import placement

    monkeypatch.setattr(placement, "controller_state", lambda *_a: "offline")
    status = {"providers": [{"provider": "claude", "installed": True, "auth": "ok"}]}
    assert (
        placement_refusal(
            _controller(status),  # type: ignore[arg-type]
            "claude",
            leases=_NoLeases(),  # type: ignore[arg-type]
            now=datetime.now(UTC),
            interval_seconds=30,
            waking=True,
            box_starting=True,
        )
        is None
    )


def test_machine_starting_is_a_known_reason_code():
    assert reason_codes.MACHINE_STARTING in reason_codes.ALL_REASON_CODES
