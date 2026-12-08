"""Signing a provider in on a cloud machine, or checking one, wakes it when it
was put to sleep when idle, as a message to one of its agents would: the
operation waits for it and runs once it is back. A machine its owner stopped,
or one an administrator holds stopped, is left as it is. Against Postgres,
with real agent management."""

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
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    cookies_for,
)
from tests.telemetry_records import RecordingSink


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


async def test_a_recheck_wakes_a_sleeping_machine_and_no_stopped_one(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    machine = await _claim(harness.session_factory, owner)
    async with _hosted_app(harness.session_factory, owner) as hosted:
        code = (await _prepare(hosted, machine.id))["controllers"][0]["enrollment_code"]
    async with harness.client() as client:
        enrolled = await _enroll(client, code)

        async def recheck() -> None:
            created = await client.post(
                "/gateway/management/operations",
                json={
                    "controller_id": enrolled["controller_id"],
                    "kind": "provider.recheck",
                    "params": {"provider": "claude"},
                },
                cookies=cookies_for(owner),
            )
            # Taken either way: it runs once the machine is back.
            assert created.status_code == 201, created.text
            assert created.json()["state"] == "pending"

        await _update(
            harness.session_factory,
            machine.id,
            state="stopped",
            desired_state="stopped",
            stop_reason="idle",
        )
        await recheck()
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("running", None)

        await _update(
            harness.session_factory,
            machine.id,
            desired_state="stopped",
            stop_reason="owner",
        )
        await recheck()
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("stopped", "owner")

        await _update(harness.session_factory, machine.id, stop_reason="admin")
        await recheck()
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("stopped", "admin")
    assert reported.events("cloud_machine_woken") == [{"trigger": "provider_setup"}]
