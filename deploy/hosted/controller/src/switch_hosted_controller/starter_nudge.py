"""Nudging a box whose starter is waiting, so it sees its Secrets at once.

A running box's starter waits for its enrolment code (or the `registered`
mark) and its proxy login to appear in the Secret volumes it mounts. A warm
pool box given to its person is running already, so the scaler writes its code
into the Secret while it waits, and the egress lists service writes its login.
The kubelet only refreshes a mounted Secret when it syncs the pod, which on
its own happens a minute or more later. Changing the pod makes the kubelet sync
it now, so the scaler sets one annotation on it (`KubeApi.nudge_box`): right
away when it first sees the starter waiting, again right after it writes the
box's code (`fresh`, which starts the count afresh), then at most every
`EVERY_S` seconds while it still waits, `MOST` times in all: about a minute.
Every 2 seconds, a login egress-lists writes after the code (usually within
seconds of the claim) is shown within 2 seconds of being written, without the
scaler reading the login Secret, which it has no right to. The value is a time
in whole seconds, never anything from the Secrets, and each one is later than
the last, so every nudge really changes the pod.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

EVERY_S = 2.0
MOST = 30  # about a minute of nudges, then the kubelet's own sync is all it waits for


class StarterNudge:
    def __init__(
        self,
        kube: Any,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ):
        self._kube = kube
        self._clock = clock
        self._wall = wall
        self._last: dict[str, float] = {}
        self._count: dict[str, int] = {}
        self._stamp: dict[str, int] = {}

    def waiting(self, machine_id: str, namespace: str, fresh: bool = False) -> bool:
        """The box's starter is waiting: nudge it now if it's due. `fresh`: its code was just written, so nudge now
        and start the count again. True when it was nudged."""
        if fresh:
            self._count.pop(machine_id, None)
            self._last.pop(machine_id, None)
        count = self._count.get(machine_id, 0)
        last = self._last.get(machine_id)
        if count >= MOST or (last is not None and self._clock() - last < EVERY_S):
            return False
        self._count[machine_id] = count + 1
        self._last[machine_id] = self._clock()
        # Whole seconds, and always past the last one: an unchanged value wouldn't change the pod.
        stamp = max(int(self._wall()), self._stamp.get(machine_id, 0) + 1)
        self._stamp[machine_id] = stamp
        try:
            self._kube.nudge_box(namespace, stamp)
        except Exception as exc:
            logger.warning(
                "Machine %s: could not nudge its waiting box (%s); the kubelet's own refresh will do.",
                machine_id,
                type(exc).__name__,
            )
            return False
        return True

    def done(self, machine_id: str) -> None:
        """The starter isn't waiting (any more): a later wait starts afresh."""
        self._last.pop(machine_id, None)
        self._count.pop(machine_id, None)
        self._stamp.pop(
            machine_id, None
        )  # nothing kept for a box that's done; the clock has moved on anyway
