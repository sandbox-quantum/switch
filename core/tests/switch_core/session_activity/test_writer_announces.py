"""The service announces the steps it records once they have committed.

A transaction that sends a `NOTIFY` holds every other notifying commit in the
database back until it is durable, so the trigger on `session_activity_items`
stands down for the service's transactions, and the service hands the same
announcement to the process's `Announcer` after its commit. Every other writer
still announces through the trigger.

Against real PostgreSQL with a real `LISTEN`: what a listener hears is the
point.
"""

from __future__ import annotations

import json

from switch_core.announcer import Announcer
from switch_core.db.session_activity_notify_ddl import SESSION_ACTIVITY_CHANNEL
from switch_core.tenant_context import current_tenant_id
from tests.switch_core.test_announcer import heard

from .conftest import AGENT
from .test_service import SESSION, _step

CHANNELS = (SESSION_ACTIVITY_CHANNEL,)


def _announced(tenant_id: str, *, revision: int) -> dict[str, object]:
    """What the trigger announces for the step `_step` reports."""
    return {
        "table": "session_activity_items",
        "key": {
            "tenant_id": tenant_id,
            "agent_id": AGENT,
            "session_id": SESSION,
            "room_id": None,
            "key": "turn-1",
            "item_id": "tool-1",
            "revision": revision,
        },
    }


def _tenant() -> str:
    tenant = current_tenant_id()
    assert tenant is not None
    return tenant


async def test_the_transaction_sends_nothing_and_the_announcer_sends_it_after(
    postgres_url, session_factory, service
):
    announcer = Announcer(session_factory)

    async with heard(postgres_url, CHANNELS) as during:
        assert await service.report_item(
            AGENT, SESSION, **_step(revision=1), announcer=announcer
        )
    assert during == []
    assert announcer.unsent == 1

    async with heard(postgres_url, CHANNELS) as after:
        await announcer.start()
        await announcer.stop()
    assert [(channel, json.loads(payload)) for channel, payload in after] == [
        (SESSION_ACTIVITY_CHANNEL, _announced(_tenant(), revision=1))
    ]


async def test_without_an_announcer_the_trigger_announces_the_same(
    postgres_url, service
):
    async with heard(postgres_url, CHANNELS) as announcements:
        assert await service.report_item(AGENT, SESSION, **_step(revision=1))
    assert [(channel, json.loads(payload)) for channel, payload in announcements] == [
        (SESSION_ACTIVITY_CHANNEL, _announced(_tenant(), revision=1))
    ]


async def test_a_step_that_moves_nothing_announces_nothing(
    postgres_url, session_factory, service
):
    announcer = Announcer(session_factory)
    await service.report_item(AGENT, SESSION, **_step(revision=2), announcer=announcer)
    assert announcer.unsent == 1

    assert not await service.report_item(
        AGENT, SESSION, **_step(revision=1), announcer=announcer
    )
    assert announcer.unsent == 1


async def test_a_listener_hears_a_step_the_announcer_sent(
    session_factory, service, changes
):
    announcer = Announcer(session_factory)
    await announcer.start()
    try:
        await service.report_item(AGENT, SESSION, **_step(), announcer=announcer)
        await changes.expect([("activity", "turn-1")])
    finally:
        await announcer.stop()
