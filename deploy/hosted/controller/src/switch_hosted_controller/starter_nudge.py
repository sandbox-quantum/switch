"""Nudging a box whose starter is waiting, so it sees its Secrets at once.

A running box's starter waits for its enrolment code (or the `registered`
mark) and its proxy login to appear in the Secret volumes it mounts. A warm
pool box given to its person is running already, so the scaler writes its code
into the Secret while it waits, and the egress lists service writes its login.
The kubelet only refreshes a mounted Secret when it syncs the pod, which on
its own happens a minute or more later. Changing the pod makes the kubelet sync
it now, so the scaler sets one annotation on it (`KubeApi.nudge_box`): right
away when it first sees the starter waiting, then at most every
`EVERY_S` seconds while it still waits, `MOST` times in all, which also catches
a login written after the code. The value is a time in whole seconds, never
anything from the Secrets.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

EVERY_S = 10.0
MOST = 6  # about a minute of nudges, then the kubelet's own sync is all it waits for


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

    def waiting(self, machine_id: str, namespace: str) -> bool:
        """The box's starter is waiting: nudge it now if it's due. True when it was nudged."""
        count = self._count.get(machine_id, 0)
        last = self._last.get(machine_id)
        if count >= MOST or (last is not None and self._clock() - last < EVERY_S):
            return False
        self._count[machine_id] = count + 1
        self._last[machine_id] = self._clock()
        try:
            self._kube.nudge_box(namespace, int(self._wall()))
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
