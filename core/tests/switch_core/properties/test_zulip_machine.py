"""The Zulip bridge hears each message once, against `zulip_machine.py`.

One Zulip bridge on two processes sharing Postgres, listening through
`FakeZulip`'s event queue: messages in topics and general chat, poison
messages, messages while the bridge catches up, dropped queues, failed calls
and hand-overs.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.shards import Shard
from tests.switch_core.properties.zulip_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_the_zulip_bridge_hears_each_message_once(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_a_message_written_while_the_bridge_catches_up_is_heard(
    postgres_schema: str,
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        machine.person_posts(general_chat=False, new_topic=True)
        machine.post_while_catching_up()
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
@pytest.mark.parametrize(
    "how", ["a bad gateway", "a rate limit", "a dropped connection", "a refusal"]
)
def test_a_message_whose_relay_failed_is_heard_once_it_works(
    postgres_schema: str, how: str
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        machine.fail_a_call("a topic lookup", how)
        machine.person_posts(general_chat=False, new_topic=True)
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_a_hand_over_between_two_saves_of_the_position_loses_nothing(
    postgres_schema: str,
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        for _ in range(3):
            machine.person_posts(general_chat=False, new_topic=False)
        machine.hand_over()
        machine.person_posts(general_chat=True, new_topic=False)
        machine.hand_over()
        machine.person_posts(general_chat=False, new_topic=True)
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_a_hand_over_before_a_failed_relay_is_read_again_loses_nothing(
    postgres_schema: str,
) -> None:
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.person_posts(general_chat=False, new_topic=True)
        machine.hand_over_before_a_rewalk()
        assert COVERAGE["handed over before a failed relay was read again"] == 1, (
            "the holder read the message again before it was shut down"
        )
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_a_hand_over_while_the_bridge_catches_up_loses_nothing(
    postgres_schema: str,
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        machine.person_posts(general_chat=False, new_topic=True)
        machine.hand_over_while_catching_up()
        machine.person_posts(general_chat=True, new_topic=False)
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
@pytest.mark.parametrize("stalled", [False, True], ids=["shut down", "stalled"])
def test_a_hand_over_while_a_relayed_message_is_marked_read_loses_nothing(
    postgres_schema: str, stalled: bool
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        machine.person_posts(general_chat=False, new_topic=True)
        machine.hand_over_while_marking_read(stalled=stalled)
        machine.person_posts(general_chat=True, new_topic=False)
        machine.settle()
    finally:
        machine.teardown()


@pytest.mark.property("bridge.zulip-heard-exactly-once")
def test_messages_survive_a_hand_over_and_a_poison_message_stays_out(
    postgres_schema: str,
) -> None:
    machine = machine_on(postgres_schema)()
    try:
        machine.person_posts(general_chat=True, new_topic=False)
        machine.poison_post()
        machine.hand_over()
        machine.person_posts(general_chat=False, new_topic=True)
        machine.drop_the_queue()
        machine.person_posts(general_chat=True, new_topic=False)
        machine.settle()
    finally:
        machine.teardown()
