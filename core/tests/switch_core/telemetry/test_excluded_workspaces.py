"""Workspaces left out of product telemetry by name
(`TELEMETRY_EXCLUDED_WORKSPACES`, `telemetry/excluded.py`): a load test's
workspace sends nothing, every other workspace sends as before, and nothing
is lost while a workspace's name is being read.

No database: the name reader is a stand-in, so what is tested is who is left
out and what happens to events meanwhile.
"""

from __future__ import annotations

import asyncio

import pytest

from switch_core.telemetry.excluded import (
    FAILED_READ_BACKOFF_SECONDS,
    MAX_HELD,
    NAME_TTL_SECONDS,
    ExcludedWorkspaces,
)
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.tenant_context import tenant_scope
from tests.telemetry_records import RecordingSink

WOKEN = {"trigger": "message"}
LOAD = "11111111-1111-4111-8111-111111111111"
CUSTOMER = "22222222-2222-4222-8222-222222222222"


class Names:
    """Workspace names by id, counting reads, failing on demand."""

    def __init__(self, names: dict[str, str]) -> None:
        self.names = dict(names)
        self.reads: list[str] = []
        self.failing = False
        self.gate: asyncio.Event | None = None

    async def __call__(self, workspace_id: str) -> str | None:
        self.reads.append(workspace_id)
        if self.gate is not None:
            await self.gate.wait()
        if self.failing:
            raise RuntimeError("the database is away")
        return self.names.get(workspace_id)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def telemetry(
    patterns: list[str], names: Names, clock: Clock | None = None
) -> tuple[TelemetryService, RecordingSink]:
    sink = RecordingSink()
    service = TelemetryService(
        sink=sink,
        enabled=True,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="switch_cloud",
        pseudonyms=Pseudonyms(bytes(32)),
        excluded=ExcludedWorkspaces(patterns, names, clock=clock or Clock()),
    )
    return service, sink


async def settled() -> None:
    """Let the name reads under way finish."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("name", "left_out"),
    [
        ("prod-loadtest-01", True),
        ("PROD-LoadTest-nightly", True),
        ("  prod-loadtest-7 ", True),
        ("prod-loadtest", False),
        ("my prod-loadtest-01", False),
        ("Acme", False),
        ("", False),
        (None, False),
    ],
)
def test_a_workspace_is_left_out_by_its_name_whatever_its_case(
    name: str | None, left_out: bool
) -> None:
    excluded = ExcludedWorkspaces(["prod-loadtest-*"], Names({}))
    assert excluded.matches(name) is left_out


async def test_a_load_test_workspace_sends_nothing_and_a_customer_sends_as_before() -> (
    None
):
    names = Names({LOAD: "prod-loadtest-01", CUSTOMER: "Acme"})
    service, sink = telemetry(["prod-loadtest-*"], names)

    for _ in range(3):
        with tenant_scope(LOAD):
            service.emit("cloud_machine_woken", **WOKEN)
        with tenant_scope(CUSTOMER):
            service.emit("cloud_machine_woken", **WOKEN)
    await settled()

    # The customer's three, and none of the load test's.
    assert sink.events("cloud_machine_woken") == [WOKEN] * 3
    # Each workspace's name is read once, not once an event.
    assert sorted(names.reads) == sorted([LOAD, CUSTOMER])


async def test_events_wait_for_a_first_name_read_and_none_is_lost() -> None:
    names = Names({LOAD: "prod-loadtest-01", CUSTOMER: "Acme"})
    names.gate = asyncio.Event()
    service, sink = telemetry(["prod-loadtest-*"], names)

    with tenant_scope(CUSTOMER):
        service.emit("cloud_machine_woken", **WOKEN)
        service.emit("cloud_machine_woken", **WOKEN)
    with tenant_scope(LOAD):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    # Held while the names are read: nothing sent yet, nothing dropped.
    assert sink.sent == []

    names.gate.set()
    await settled()
    assert sink.events("cloud_machine_woken") == [WOKEN] * 2


async def test_an_event_of_no_workspace_is_always_sent() -> None:
    names = Names({})
    service, sink = telemetry(["prod-loadtest-*"], names)

    service.emit("cloud_machine_woken", **WOKEN)

    assert sink.events("cloud_machine_woken") == [WOKEN]
    assert names.reads == []


async def test_with_no_pattern_nothing_is_read_or_held() -> None:
    names = Names({LOAD: "prod-loadtest-01"})
    service, sink = telemetry([], names)

    with tenant_scope(LOAD):
        service.emit("cloud_machine_woken", **WOKEN)

    assert sink.events("cloud_machine_woken") == [WOKEN]
    assert names.reads == []


async def test_a_name_that_cannot_be_read_sends_the_events_and_is_tried_again() -> None:
    names = Names({CUSTOMER: "Acme"})
    names.failing = True
    clock = Clock()
    service, sink = telemetry(["prod-loadtest-*"], names, clock)

    with tenant_scope(CUSTOMER):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    # A database in trouble does not cost a customer their events.
    assert sink.events("cloud_machine_woken") == [WOKEN]

    # Not read again at once, then again after the back-off.
    with tenant_scope(CUSTOMER):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    assert names.reads == [CUSTOMER]
    clock.now += FAILED_READ_BACKOFF_SECONDS
    names.failing = False
    with tenant_scope(CUSTOMER):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    assert names.reads == [CUSTOMER, CUSTOMER]
    assert sink.events("cloud_machine_woken") == [WOKEN] * 3


async def test_a_workspace_renamed_to_the_pattern_is_left_out_once_its_name_is_read_again() -> (
    None
):
    names = Names({LOAD: "Scratch"})
    clock = Clock()
    service, sink = telemetry(["prod-loadtest-*"], names, clock)

    with tenant_scope(LOAD):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    assert len(sink.sent) == 1

    names.names[LOAD] = "prod-loadtest-01"
    clock.now += NAME_TTL_SECONDS
    with tenant_scope(LOAD):
        # The last answer stands for this one, while the name is read again.
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()
    with tenant_scope(LOAD):
        service.emit("cloud_machine_woken", **WOKEN)
    await settled()

    assert len(sink.sent) == 2


async def test_past_the_most_it_holds_events_are_sent_rather_than_kept() -> None:
    names = Names({CUSTOMER: "Acme"})
    names.gate = asyncio.Event()
    service, sink = telemetry(["prod-loadtest-*"], names)

    with tenant_scope(CUSTOMER):
        for _ in range(MAX_HELD + 5):
            service.emit("cloud_machine_woken", **WOKEN)
    # The first MAX_HELD wait for the name; the rest went straight out.
    assert len(sink.sent) == 5

    names.gate.set()
    await settled()
    assert len(sink.sent) == MAX_HELD + 5


async def test_the_daily_counts_ask_by_reading_the_name() -> None:
    names = Names({LOAD: "prod-loadtest-01", CUSTOMER: "Acme"})
    excluded = ExcludedWorkspaces(["prod-loadtest-*"], names)

    assert await excluded.excluded(LOAD) is True
    assert await excluded.excluded(CUSTOMER) is False
    # Kept: asking again reads nothing.
    assert await excluded.excluded(LOAD) is True
    assert names.reads == [LOAD, CUSTOMER]


async def test_a_task_started_in_a_workspace_reports_for_it() -> None:
    """A milestone is reported from a task of its own (`milestones.reach`).
    The task takes the workspace bound when it was started with it, so what
    it reports for a load test's workspace is left out too."""
    names = Names({LOAD: "prod-loadtest-01", CUSTOMER: "Acme"})
    service, sink = telemetry(["prod-loadtest-*"], names)

    async def report() -> None:
        service.emit("cloud_machine_woken", **WOKEN)

    with tenant_scope(LOAD):
        for_load = asyncio.get_running_loop().create_task(report())
    with tenant_scope(CUSTOMER):
        for_customer = asyncio.get_running_loop().create_task(report())
    await asyncio.gather(for_load, for_customer)
    await settled()

    assert sink.events("cloud_machine_woken") == [WOKEN]
