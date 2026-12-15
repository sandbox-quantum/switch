"""How many messages one room, and one workspace, take whoever sends them.

Each sender's own allowance (`send_limits.py`) is kept in the memory of the
process they reach, so it does not bound what many senders write together, nor
one sender whose calls are spread over several processes. These ceilings do,
for a room and for a workspace: a token bucket each, `burst` messages at once,
then `per_minute`.

Every process keeps its own buckets with the ceiling divided by
`core_replicas`, the number of processes the deployment runs, so the
processes' shares add up to the ceiling. Each share is at least one message
at once, so where `burst` is below `core_replicas` the processes together let
`core_replicas` through at once rather than `burst`. No process asks another,
or the database, before a message: the check costs a dictionary lookup. The
ceiling holds exactly while as many processes run as `core_replicas` says;
one more, as during a rolling restart, lets through at most
`(core_replicas + 1) / core_replicas` of it. The price is that a room whose
senders all reach one process, as a bridged room's people all reach the
process holding its bridge, gets that process's share, a `core_replicas`-th
of the ceiling, which the defaults leave room for. One sender spread over
every process still gets at most `core_replicas` times their own allowance,
within these ceilings.

A post is admitted once, where it enters Switch, together with its sender's
own allowance (`admit`): all three are asked before any is drawn on, so a
refusal by one costs nothing from the others, and a post with several files
is never refused part way through. What Switch posts itself (notices, a
schedule's run, which has its room's allowance of its own) is not held to
these ceilings.

A refusal is a `SendRateLimited`, so every path that admits messages answers
it as it answers a sender's own allowance running out: 429 with when to send
again, a bridged person told once per run of refusals, each sender for
themselves.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from switch_core.delivery.send_limits import STOP_COMMANDS, SendRateLimited
from switch_core.observability.catalogue import MESSAGES_REFUSED
from switch_core.observability.metrics import metrics

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

Scope = Literal["room", "workspace"]

# Past this many buckets, the ones that have refilled are forgotten: a full
# bucket is what a room or workspace not yet seen gets anyway.
_FORGET_FULL_PAST = 10_000


class CeilingReached(SendRateLimited):
    """A room or workspace taking messages faster than its ceiling."""

    def __init__(
        self,
        *,
        scope: Scope,
        retry_after: float,
        burst: int,
        per_minute: float,
        first: bool,
    ) -> None:
        self.retry_after = retry_after
        self.first = first
        self.scope = scope
        wait = max(1, math.ceil(retry_after))
        Exception.__init__(
            self,
            f"This {scope} is taking messages faster than Switch accepts in one "
            f"{scope} ({burst} at once, then {per_minute:g} a minute), whoever "
            f"sends them. Wait {wait} second{'s' if wait != 1 else ''} and send "
            "it again.",
        )


@dataclass
class _Bucket:
    tokens: float
    updated: float
    # The senders told it was full since it was last full again.
    told: set[str] = field(default_factory=set)


class _Ceiling:
    """One scope's buckets in this process."""

    def __init__(
        self,
        scope: Scope,
        *,
        burst: int,
        per_minute: float,
        share: int,
        clock: Callable[[], float],
    ) -> None:
        self.scope: Scope = scope
        self.burst = burst
        self.per_minute = per_minute
        # At least one message at once in each process, or none would pass.
        self._burst = max(1.0, burst / share)
        self._per_second = per_minute / 60 / share
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._forget_past = _FORGET_FULL_PAST

    def refusal(self, key: str, sender: str) -> CeilingReached | None:
        """The refusal to raise for `sender` when `key`'s bucket is spent, or
        None when it has one to give; takes nothing (`take`)."""
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            self._forget_full(now)
            bucket = self._buckets[key] = _Bucket(tokens=self._burst, updated=now)
        else:
            bucket.tokens = min(
                self._burst, bucket.tokens + (now - bucket.updated) * self._per_second
            )
            bucket.updated = now
        if bucket.tokens >= self._burst:
            bucket.told.clear()
        if bucket.tokens >= 1:
            return None
        first = sender not in bucket.told
        bucket.told.add(sender)
        return CeilingReached(
            scope=self.scope,
            retry_after=(1 - bucket.tokens) / self._per_second,
            burst=self.burst,
            per_minute=self.per_minute,
            first=first,
        )

    def take(self, key: str) -> None:
        self._buckets[key].tokens -= 1

    def _forget_full(self, now: float) -> None:
        if len(self._buckets) < self._forget_past:
            return
        refill = self._burst / self._per_second
        self._buckets = {
            key: bucket
            for key, bucket in self._buckets.items()
            if now - bucket.updated < refill
        }
        self._forget_past = max(_FORGET_FULL_PAST, 2 * len(self._buckets))


class SendCeilings:
    """The room and workspace ceilings this process holds its share of. One
    per process, given to the router (`MessageRouter.use_ceilings`)."""

    def __init__(
        self,
        *,
        room_burst: int,
        room_per_minute: float,
        workspace_burst: int,
        workspace_per_minute: float,
        processes: int,
        clock: Callable[[], float],
    ) -> None:
        self._room = _Ceiling(
            "room",
            burst=room_burst,
            per_minute=room_per_minute,
            share=processes,
            clock=clock,
        )
        self._workspace = _Ceiling(
            "workspace",
            burst=workspace_burst,
            per_minute=workspace_per_minute,
            share=processes,
            clock=clock,
        )

    @classmethod
    def from_config(
        cls, config: SwitchConfig, *, clock: Callable[[], float]
    ) -> SendCeilings:
        return cls(
            room_burst=config.room_message_burst,
            room_per_minute=config.room_messages_per_minute,
            workspace_burst=config.workspace_message_burst,
            workspace_per_minute=config.workspace_messages_per_minute,
            processes=config.core_replicas,
            clock=clock,
        )

    def admit(
        self,
        tenant_id: str,
        room_key: str,
        sender: str,
        *,
        command: object,
        actor: str,
        own: Callable[[], None],
    ) -> None:
        """Let one post, or the room command `command` (None for a post), from
        `sender` into the room `room_key` of workspace `tenant_id`, together
        with the sender's own allowance: `own` admits them there and raises if
        it refuses. Raises `CeilingReached` naming the ceiling that is full.
        Every limit is asked before any is drawn on, so a refusal by one takes
        nothing from the others. A command that stops an agent
        (`STOP_COMMANDS`) is held to the sender's own limits alone, which let
        it through."""
        if command in STOP_COMMANDS:
            own()
            return
        room = f"{tenant_id}:{room_key}"
        for ceiling, key in ((self._workspace, tenant_id), (self._room, room)):
            refused = ceiling.refusal(key, sender)
            if refused is not None:
                metrics().increment(
                    MESSAGES_REFUSED, {"reason": refused.reason, "actor": actor}
                )
                raise refused
        own()
        self._workspace.take(tenant_id)
        self._room.take(room)
