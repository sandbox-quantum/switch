"""The room and workspace ceilings: what many senders, and one sender over
several processes, can write together (`delivery/send_ceilings.py`)."""

from __future__ import annotations

import pytest

from switch_core.config import SwitchConfig
from switch_core.delivery.send_ceilings import CeilingReached, SendCeilings
from switch_core.delivery.send_limits import SendLimits, SendRateLimited

TENANT = "tenant-a"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _ceilings(
    clock: _Clock,
    *,
    processes: int = 1,
    room_burst: int = 1000,
    room_per_minute: float = 60.0,
    workspace_burst: int = 1000,
    workspace_per_minute: float = 60.0,
) -> SendCeilings:
    return SendCeilings(
        room_burst=room_burst,
        room_per_minute=room_per_minute,
        workspace_burst=workspace_burst,
        workspace_per_minute=workspace_per_minute,
        processes=processes,
        clock=clock,
    )


def _limits(clock: _Clock, *, burst: int = 1000) -> SendLimits:
    return SendLimits(
        max_message_chars=1000, burst=burst, per_second=0.001, clock=clock
    )


def _post(
    ceilings: SendCeilings,
    limits: SendLimits,
    room: str,
    sender: str,
    *,
    command: str | None = None,
) -> None:
    """One post as every path admits it: the ceilings with the sender's own
    allowance."""
    own = (
        (lambda: limits.admit(sender, "hello", actor="agent"))
        if command is None
        else (lambda: limits.admit_command(sender, command, "", actor="agent"))
    )
    ceilings.admit(TENANT, room, sender, command=command, actor="agent", own=own)


def _admitted(
    ceilings: SendCeilings, limits: SendLimits, room: str, count: int, sender: str
) -> int:
    taken = 0
    for _ in range(count):
        try:
            _post(ceilings, limits, room, sender)
        except SendRateLimited:
            continue
        taken += 1
    return taken


def test_many_senders_together_stop_at_the_workspace_ceiling() -> None:
    """The ceiling is the workspace's, not a sender's: 40 senders sending in
    turn across 4 rooms get 20 through between them, then none, and each is
    told once."""
    clock = _Clock()
    ceilings = _ceilings(clock, workspace_burst=20)
    limits = _limits(clock, burst=30)
    refused: dict[str, list[CeilingReached]] = {}
    through = 0
    for n in range(80):
        sender = f"agent-{n % 40}"
        try:
            _post(ceilings, limits, f"!room-{n % 4}", sender)
        except CeilingReached as e:
            refused.setdefault(sender, []).append(e)
        else:
            through += 1

    assert through == 20
    first = next(iter(refused.values()))[0]
    assert first.scope == "workspace"
    assert "This workspace is taking messages faster" in str(first)
    assert all(told[0].first for told in refused.values())
    assert not any(e.first for told in refused.values() for e in told[1:])


def test_a_room_has_a_ceiling_of_its_own_and_the_others_carry_on() -> None:
    clock = _Clock()
    ceilings = _ceilings(clock, room_burst=5)
    limits = _limits(clock)

    assert _admitted(ceilings, limits, "!busy", 8, "ada") == 5
    assert _admitted(ceilings, limits, "!quiet", 3, "ada") == 3
    with pytest.raises(CeilingReached) as refused:
        _post(ceilings, limits, "!busy", "bo")
    assert refused.value.scope == "room"
    assert refused.value.first
    assert refused.value.retry_after == pytest.approx(1.0)


def test_each_sender_is_told_once_until_the_room_refills() -> None:
    """A run of refusals tells each sender the first time they meet it, not
    only the first sender, and begins again once the room has refilled."""
    clock = _Clock()
    ceilings = _ceilings(clock, room_burst=1, room_per_minute=60.0)
    limits = _limits(clock)
    _post(ceilings, limits, "!room", "ada")

    seen: list[tuple[str, bool]] = []
    for sender in ["ada", "bo", "ada", "bo"]:
        with pytest.raises(CeilingReached) as refused:
            _post(ceilings, limits, "!room", sender)
        seen.append((sender, refused.value.first))
    clock.now += 1.0
    _post(ceilings, limits, "!room", "ada")
    with pytest.raises(CeilingReached) as again:
        _post(ceilings, limits, "!room", "bo")

    assert seen == [("ada", True), ("bo", True), ("ada", False), ("bo", False)]
    assert again.value.first


def test_a_refusal_by_any_one_limit_takes_nothing_from_the_others() -> None:
    clock = _Clock()
    ceilings = _ceilings(clock, room_burst=2)
    limits = _limits(clock, burst=1)

    _post(ceilings, limits, "!room", "ada")
    with pytest.raises(SendRateLimited):
        _post(ceilings, limits, "!room", "ada")
    _post(ceilings, limits, "!room", "bo")
    with pytest.raises(CeilingReached):
        _post(ceilings, limits, "!room", "cy")
    clock.now += 1.0
    _post(ceilings, limits, "!room", "cy")


def test_two_processes_hold_the_ceiling_between_them() -> None:
    """Each of two processes keeps half: a room's messages spread over both
    get no more through than the ceiling, however they are spread."""
    clock = _Clock()
    one = _ceilings(clock, processes=2, room_burst=10)
    two = _ceilings(clock, processes=2, room_burst=10)
    limits = _limits(clock)

    assert (
        _admitted(one, limits, "!room", 20, "ada")
        + _admitted(two, limits, "!room", 20, "bo")
        == 10
    )
    clock.now += 60.0
    assert (
        _admitted(one, limits, "!room", 200, "ada")
        + _admitted(two, limits, "!room", 200, "bo")
        == 10
    )


def test_one_sender_over_two_processes_stays_within_the_stated_factor() -> None:
    """A sender's own allowance is kept per process, so over two it gets at
    most twice its burst; the room's ceiling holds whatever the spread."""
    clock = _Clock()
    pods = [
        (_ceilings(clock, processes=2, room_burst=40), _limits(clock, burst=30))
        for _ in range(2)
    ]
    sent = 0
    for n in range(200):
        ceilings, limits = pods[n % 2]
        try:
            _post(ceilings, limits, "!room", "agent-1")
        except SendRateLimited:
            continue
        sent += 1

    assert sent == 40
    assert sent <= 2 * 30


@pytest.mark.parametrize("command", ["interrupt", "interrupt-all-agents"])
def test_a_command_that_stops_an_agent_is_never_held_back(command: str) -> None:
    clock = _Clock()
    ceilings = _ceilings(clock, room_burst=1, workspace_burst=1)
    limits = _limits(clock)
    _post(ceilings, limits, "!room", "ada")

    for _ in range(5):
        _post(ceilings, limits, "!room", "ada", command=command)
    with pytest.raises(CeilingReached):
        _post(ceilings, limits, "!room", "ada", command="invite-agent")


def test_each_process_keeps_at_least_one_at_once() -> None:
    clock = _Clock()
    ceilings = _ceilings(clock, processes=4, room_burst=2)
    assert _admitted(ceilings, _limits(clock), "!room", 3, "ada") == 1


def test_the_defaults_come_from_config() -> None:
    config = SwitchConfig.model_construct(core_replicas=3)
    ceilings = SendCeilings.from_config(config, clock=_Clock())
    assert _admitted(ceilings, _limits(_Clock()), "!room", 100, "ada") == 20
