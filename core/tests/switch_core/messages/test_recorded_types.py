"""The classification has to keep up with the dispatch table.

A custom event type added to `Consumer._EVENT_DISPATCH` without a decision
here is recorded by default, which is the safe direction but not a decision.
These tests make the omission visible instead of letting it ride.
"""

from switch_core.clients.consumer import Consumer
from switch_core.messages.recorded_types import (
    EPHEMERAL,
    NOT_RECORDED,
    RETIRED,
    TELEMETRY,
    should_record,
)

# The custom types recorded in a room's order: a person typing
# `!invite-agent` into a room, and a change to one of the room's items, which
# a client's chat stream resumes from.
RECORDED_CUSTOM_TYPES = frozenset({"com.switch.command", "com.switch.item"})


def test_every_dispatched_type_is_classified():
    dispatched = set(Consumer._EVENT_DISPATCH)
    unclassified = dispatched - NOT_RECORDED - RECORDED_CUSTOM_TYPES
    assert not unclassified, (
        "These custom event types are neither recorded nor denied. Decide "
        "which they are in switch_core/messages/recorded_types.py: "
        f"{sorted(unclassified)}"
    )


def test_classification_names_no_type_that_is_never_dispatched():
    dispatched = set(Consumer._EVENT_DISPATCH)
    stale = (NOT_RECORDED | RECORDED_CUSTOM_TYPES) - dispatched - RETIRED
    assert not stale, f"Classified but no longer dispatched: {sorted(stale)}"


def test_retired_types_are_the_ones_nothing_dispatches():
    """The set exists for types the code no longer has. A name that is back in
    the dispatch table is a live type and belongs in a live bucket."""
    revived = RETIRED & set(Consumer._EVENT_DISPATCH)
    assert not revived, f"Retired but dispatched again: {sorted(revived)}"


def test_a_retired_type_is_still_classified():
    """History outlives the code that wrote it: an event of a deleted type is
    still on the bus, and a walk over that history has to know what it was."""
    assert not should_record("com.switch.mediation.tool_result")
    assert not should_record("com.switch.task.delegate")


def test_the_buckets_do_not_overlap():
    buckets = [EPHEMERAL, TELEMETRY, RETIRED]
    total = sum(len(bucket) for bucket in buckets)
    assert total == len(NOT_RECORDED)


def test_conversation_is_recorded():
    assert should_record("m.room.message")
    assert should_record("com.switch.command")


def test_bus_traffic_is_not_recorded():
    assert not should_record("com.switch.agent.runtime_state")
    assert not should_record("com.switch.report.llm_call")


def test_the_unimplemented_observe_prefix_is_not_recorded():
    assert not should_record("com.switch.observe.anything")


def test_an_unknown_type_is_recorded_rather_than_dropped():
    """The denylist fails towards keeping too much, never towards silence."""
    assert should_record("com.switch.something.nobody.has.written.yet")
