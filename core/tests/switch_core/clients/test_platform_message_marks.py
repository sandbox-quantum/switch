"""What a platform message carries when a room schedule posts it: the schedule
it came from, for the agents it wakes, and the room-only flag a quiet
schedule sets, for the bridge."""

from __future__ import annotations

from typing import Any

from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    PLATFORM_MARKER,
    ROOM_ONLY_FLAG,
    OnBehalfOf,
    platform_schedule_id,
    stays_in_room,
)


def _posting() -> tuple[SystemActor, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []
    actor = object.__new__(SystemActor)

    async def send_message(room_id: str, body: str, **kwargs: Any) -> str:
        sent.append(kwargs["extra_content"])
        return "$posted"

    actor.send_message = send_message  # type: ignore[method-assign]
    return actor, sent


async def test_a_quiet_schedules_post_names_it_and_stays_in_the_room() -> None:
    actor, sent = _posting()

    await actor.send_platform_message(
        "!r:test",
        "@triage Sweep.",
        on_behalf_of=OnBehalfOf("user-1", "Priya"),
        schedule_id="schedule-1",
        room_only=True,
    )

    [content] = sent
    assert platform_schedule_id(content) == "schedule-1"
    assert stays_in_room(content)
    assert content[PLATFORM_MARKER]["on_behalf_of"]["user_id"] == "user-1"  # type: ignore[index]


async def test_any_other_platform_message_carries_neither() -> None:
    actor, sent = _posting()

    await actor.send_platform_message(
        "!r:test", "Kickoff.", on_behalf_of=OnBehalfOf("user-1", "Priya")
    )

    [content] = sent
    assert platform_schedule_id(content) is None
    assert not stays_in_room(content)
    assert ROOM_ONLY_FLAG not in content
