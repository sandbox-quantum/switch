"""`POST /hosted-machines/wake`: an owner coming back to an app wakes their
machine in the workspace when it was put to sleep when idle, as a message to
one of its agents would, and leaves one they stopped as it is. Against
Postgres, with real agent management."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.switch_core.gateway.test_cloud_controller_machines import (
    _claim,
    _enroll,
    _hosted_app,
    _machine,
    _prepare,
    _update,
    reported,  # noqa: F401  (fixture)
)
from tests.switch_core.management.harness import Harness, add_member, build_harness
from tests.telemetry_records import RecordingSink


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


async def test_coming_back_wakes_a_sleeping_machine_and_not_a_stopped_one(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    machine = await _claim(harness.session_factory, owner)
    async with _hosted_app(harness.session_factory, owner) as hosted:
        code = (await _prepare(hosted, machine.id))["controllers"][0]["enrollment_code"]
        async with harness.client() as client:
            await _enroll(client, code)

        await _update(
            harness.session_factory,
            machine.id,
            state="stopped",
            desired_state="stopped",
            stop_reason="idle",
        )
        woken = await hosted.post("/hosted-machines/wake")
        assert woken.status_code == 200, woken.text
        assert woken.json()["machine"]["machine_id"] == machine.id
        assert woken.json()["machine"]["sleeping"] is False
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("running", None)

        await _update(
            harness.session_factory,
            machine.id,
            desired_state="stopped",
            stop_reason="owner",
        )
        kept = await hosted.post("/hosted-machines/wake")
        assert kept.status_code == 200, kept.text
        # A machine its owner stopped stays stopped.
        assert (await _machine(harness.session_factory, machine.id)).desired_state == (
            "stopped"
        )
    assert reported.events("cloud_machine_woken") == [{"trigger": "returned"}]


async def test_coming_back_without_a_machine_answers_none(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness.session_factory, owner) as hosted:
        answered = await hosted.post("/hosted-machines/wake")
    assert answered.status_code == 200, answered.text
    assert answered.json() == {"machine": None}
