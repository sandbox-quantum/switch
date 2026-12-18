"""Signing a provider in on a cloud machine, or checking one, wakes it when it
was put to sleep when idle, as a message to one of its agents would: the
operation waits for it and runs once it is back. A machine its owner stopped,
or one an administrator holds stopped, is left as it is and the request is
refused. Against Postgres,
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

        async def recheck(status: int) -> None:
            created = await client.post(
                "/gateway/management/operations",
                json={
                    "controller_id": enrolled["controller_id"],
                    "kind": "provider.recheck",
                    "params": {"provider": "claude"},
                },
                cookies=cookies_for(owner),
            )
            assert created.status_code == status, created.text
            if status == 201:
                assert created.json()["state"] == "pending"
            else:
                assert created.json()["error"]["code"] == "machine_stopped"

        await _update(
            harness.session_factory,
            machine.id,
            state="stopped",
            desired_state="stopped",
            stop_reason="idle",
        )
        await recheck(201)
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("running", None)

        await _update(
            harness.session_factory,
            machine.id,
            desired_state="stopped",
            stop_reason="owner",
        )
        await recheck(409)
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("stopped", "owner")

        await _update(harness.session_factory, machine.id, stop_reason="admin")
        await recheck(409)
        after = await _machine(harness.session_factory, machine.id)
        assert (after.desired_state, after.stop_reason) == ("stopped", "admin")
    assert reported.events("cloud_machine_woken") == [{"trigger": "provider_setup"}]


async def test_its_owner_stopping_it_cancels_the_sign_ins_and_rechecks_waiting_for_it(
    harness: Harness,
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    machine = await _claim(harness.session_factory, owner)
    async with _hosted_app(harness.session_factory, owner) as hosted:
        code = (await _prepare(hosted, machine.id))["controllers"][0]["enrollment_code"]
        async with harness.client() as client:
            enrolled = await _enroll(client, code)
            await _update(
                harness.session_factory,
                machine.id,
                state="ready",
                desired_state="running",
                stop_reason=None,
            )
            created = await client.post(
                "/gateway/management/operations",
                json={
                    "controller_id": enrolled["controller_id"],
                    "kind": "provider.recheck",
                    "params": {"provider": "claude"},
                },
                cookies=cookies_for(owner),
            )
            assert created.status_code == 201, created.text

            revision = (await _machine(harness.session_factory, machine.id)).revision
            stopped = await hosted.post(
                f"/hosted-machines/{machine.id}/lifecycle",
                json={"action": "stop", "revision": revision},
            )
            assert stopped.status_code == 200, stopped.text

            listed = await client.get(
                "/gateway/management/operations",
                params={"controller_id": enrolled["controller_id"]},
                cookies=cookies_for(owner),
            )
            (operation,) = [o for o in listed.json() if o["id"] == created.json()["id"]]
            assert operation["state"] == "cancelled"
            assert operation["result"]["error"]["code"] == "machine_stopped"
