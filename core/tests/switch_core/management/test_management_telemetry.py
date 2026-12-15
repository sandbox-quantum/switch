"""What agent management reports to telemetry: a device enrolled
(`device_enrolled`), a device's provider login changing state
(`provider_login_changed`), and a new agent's placement refused
(`agent_create_refused`)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.management import agent_operations
from switch_core.telemetry.pseudonyms import Pseudonyms
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    create_managed_agent,
    definition,
    enroll_console,
    enroll_daemon,
    provider,
    report_status,
)
from tests.telemetry_records import RecordingSink, recording_telemetry


@pytest.fixture
def recorded(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Harness, RecordingSink]:
    telemetry, sink = recording_telemetry()
    # A refused placement is reported through the process's telemetry.
    monkeypatch.setattr(agent_operations, "current_telemetry", lambda: telemetry)
    return build_harness(session_factory, telemetry=telemetry), sink


async def test_a_login_that_changes_state_is_counted_as_the_devices_owners(
    recorded: tuple[Harness, RecordingSink],
) -> None:
    harness, sink = recorded
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, owner)
        # The device's first report says nothing changed.
        await report_status(
            client, controller, 1, providers=[provider("claude", auth="expired")]
        )
        # Unchanged, then a provider it did not report before: neither is a change.
        await report_status(
            client,
            controller,
            2,
            providers=[provider("claude", auth="expired"), provider("codex")],
        )
        await report_status(
            client,
            controller,
            3,
            providers=[
                provider("claude", auth="ok"),
                provider("codex", auth="missing"),
            ],
        )

    assert sink.events("provider_login_changed") == [
        {"provider": "claude", "auth": "ok", "placement": "console"},
        {"provider": "codex", "auth": "missing", "placement": "console"},
    ]
    records = [r for r in sink.sent if r.name == "switch_core.provider_login_changed"]
    assert {r.identity.get("user_id") for r in records} == {
        Pseudonyms(bytes(32)).of(owner.id).user_id
    }


async def test_a_login_the_device_could_not_confirm_is_counted_as_such(
    recorded: tuple[Harness, RecordingSink],
) -> None:
    harness, sink = recorded
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, owner)
        await report_status(client, controller, 1, providers=[provider("copilot")])
        await report_status(
            client, controller, 2, providers=[provider("copilot", auth="unconfirmed")]
        )

    assert sink.events("provider_login_changed") == [
        {"provider": "copilot", "auth": "unconfirmed", "placement": "console"}
    ]


async def test_a_placement_refused_from_the_gateway_is_counted_with_its_reason(
    recorded: tuple[Harness, RecordingSink],
) -> None:
    harness, sink = recorded
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, owner)
        await report_status(
            client,
            controller,
            1,
            providers=[provider("claude", auth="expired"), provider("codex")],
        )
        refused = await create_managed_agent(
            client, owner, name="reviewer", controller_id=controller.controller_id
        )
        created = await create_managed_agent(
            client,
            owner,
            name="builder",
            controller_id=controller.controller_id,
            definition_body=definition("codex"),
        )
    assert refused.status_code == 409, refused.text
    assert created.status_code == 201, created.text

    # Once, from the route that refused it, and not again from the
    # placement check underneath.
    assert sink.events("agent_create_refused") == [
        {"reason": "provider_login_expired", "from_template": False, "by_buddy": False}
    ]


async def test_a_headless_controller_enrolling_is_an_agent_controller_not_console(
    recorded: tuple[Harness, RecordingSink],
) -> None:
    """Its request carries no credential yet and a Node user agent, which
    Console's older releases also send."""
    harness, sink = recorded
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        await enroll_daemon(harness, client, owner)

    records = [r for r in sink.sent if r.name == "switch_core.device_enrolled"]
    assert [r.properties["kind"] for r in records] == ["daemon"]
    assert records[0].properties["source"] == "agent"
    assert (
        records[0].identity.get("user_id") == Pseudonyms(bytes(32)).of(owner.id).user_id
    )
