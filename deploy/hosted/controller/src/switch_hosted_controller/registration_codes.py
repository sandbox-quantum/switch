"""A box's registration code, written just before it first starts.

A box registers with Core once, using a one-time code it reads from its Secret `switch-enrol` (key `code`) when it
boots. A box's code lasts 15 minutes (Core's `MACHINE_ENROLLMENT_CODE_LIFETIME`; 30 with hosted agents v2 off), so
one written when the user was set up has usually expired by the box's first start. Instead, just before a box goes 0 -> 1 this asks Core for the machine's code (`prepare`, with the hosted
controller token the scaler already holds) and writes it into the Secret, then the scaler starts the box.

- Only for machines in the scaler's own box map, and only for a box being started or waiting to register.
- Core returns no code for a registered box, so later starts change nothing; once a box is registered its code is
  removed from the Secret, so spent codes don't linger, and the Secret is marked `registered` in its place. The box's
  starter (template t2) waits at every boot for a code or that mark, so a registered box starts again at once; the
  box itself reads the code only on its first start, and ignores the mark.
- A box that is running but never registered (its code went dead before it booted) is restarted once Core has a
  fresh code: the box reads the code only at boot.
- The code is held in a local variable for one call, written into the Secret, and dropped. It is never logged,
  returned or reported; log lines carry machine ids, namespaces and times only.
- Asks Core at most once per box every 5 minutes; Core mints a new one only once the box's last code
  has expired (so at most once per box per code lifetime).
- A box already running whose starter is waiting with no code (a warm pool box just given to its owner: it was
  started before it was anyone's, so it had no code to be given) is asked for at once, and its code written with no
  restart: the starter polls the file and picks it up when the kubelet refreshes the Secret (seconds), so the box
  keeps its head start. A refused or failed ask there is tried again after 10 seconds, not 5 minutes, so a refusal
  can't hold a claimed box back past its start limit.
Nothing here ever stops a start: every failure is logged by type and the box starts as it would have.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# In `switch-enrol`: the scaler's mark that the box has registered, so its starter needn't wait for a code. Its value
# is fixed and says nothing. Writing a code takes it out again.
REGISTERED_KEY = "registered"
REGISTERED_VALUE = "yes"
ASK_INTERVAL_S = 300.0  # at most one `prepare` per box per 5 minutes
RETRY_AFTER_REFUSAL_S = (
    10.0  # for a box whose starter is waiting: a refused or failed ask is tried again this soon
)
# A 409 for a waiting box is most often `not_bound`: a warm pool box just given to its person, whose owner Core is
# writing that moment. That clears within seconds, so it's asked again sooner.
RETRY_AFTER_CONFLICT_S = 2.0
# Core's box code lifetime (`MACHINE_ENROLLMENT_CODE_LIFETIME`, 15 minutes with hosted agents v2 on). Not used to
# decide anything here; the scaler's waits are tested against it (`box_scaler.ROOM_LIMIT_S`), so a box that waited
# for room is still on the code it was given when it's placed.
BOX_CODE_LIFETIME_S = 900.0
WAIT_BEFORE_RESTART_S = (
    90.0  # a box just started has this long to register before it counts as stuck
)


class CodeCore(Protocol):
    def prepare(self, machine_id: str) -> dict[str, Any]: ...


class CodeKube(Protocol):
    def enrol_code(self, namespace: str) -> str | None: ...  # the code in the box's Secret, or None
    def set_enrol_code(
        self, namespace: str, code: str | None
    ) -> None: ...  # None removes the code and marks the box registered


class RegistrationCodes:
    def __init__(
        self,
        core: CodeCore,
        kube: CodeKube,
        boxes: dict[str, str],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._core = core
        self._kube = kube
        self._boxes = boxes
        self._clock = clock
        self._asked: dict[str, float] = {}  # machine id -> when Core was last asked
        self._cleared: set[str] = (
            set()
        )  # machines whose Secret was emptied since this scaler started
        self._given: dict[
            str, float
        ] = {}  # machine id -> when its waiting starter was last given a code or mark

    def _ours(self, machine_id: str, namespace: str) -> bool:
        return self._boxes.get(machine_id) == namespace

    def _ask(self, machine_id: str, retry_after: float | None = None) -> list[str] | None:
        """The codes Core holds for the machine's workspaces, [] when it is registered everywhere, or None when not
        asked (too soon) or the call failed. With `retry_after`, a failed or refused ask may be made again that many
        seconds later, instead of `ASK_INTERVAL_S`."""
        now = self._clock()
        last = self._asked.get(machine_id)
        if last is not None and now - last < ASK_INTERVAL_S:
            return None
        self._asked[machine_id] = now
        failed_at = now if retry_after is None else now - ASK_INTERVAL_S + retry_after
        try:
            answer = self._core.prepare(machine_id)
        except Exception as exc:  # never stop a start over it
            if retry_after is not None and getattr(exc, "status", None) == 409:
                failed_at = now - ASK_INTERVAL_S + min(retry_after, RETRY_AFTER_CONFLICT_S)
            self._asked[machine_id] = failed_at
            logger.warning(
                "Machine %s: could not ask Core for its registration code (%s).",
                machine_id,
                type(exc).__name__,
            )
            return None
        controllers = answer.get("controllers") if isinstance(answer, dict) else None
        if not isinstance(controllers, list):
            self._asked[machine_id] = failed_at
            logger.warning("Machine %s: Core's prepare answer has no controller list.", machine_id)
            return None
        return [
            c["enrollment_code"]
            for c in controllers
            if isinstance(c, dict) and c.get("enrollment_code")
        ]

    def _write(self, machine_id: str, namespace: str, codes: list[str]) -> bool:
        if len(codes) != 1:
            logger.warning(
                "Machine %s: Core holds %d registration codes and a box takes one; none written.",
                machine_id,
                len(codes),
            )
            return False
        try:
            self._kube.set_enrol_code(namespace, codes[0])
        except Exception as exc:
            logger.warning(
                "Machine %s: could not write the registration code for %s (%s).",
                machine_id,
                namespace,
                type(exc).__name__,
            )
            return False
        self._cleared.discard(machine_id)
        logger.info(
            "Machine %s: registration code written for %s, expires within its code lifetime.",
            machine_id,
            namespace,
        )
        return True

    def before_start(self, machine_id: str, namespace: str) -> None:
        """Just before the scaler takes the box 0 -> 1: give it a live code if it isn't registered yet."""
        if not self._ours(machine_id, namespace):
            return
        codes = self._ask(machine_id)
        if codes:
            self._write(machine_id, namespace, codes)

    def starter_waiting(self, machine_id: str, namespace: str) -> bool:
        """A box running with its starter still waiting: when its Secret holds no code, ask Core now and write the
        code (or, when Core says it's registered, the `registered` mark), with no restart. The starter picks it up
        when the kubelet refreshes the Secret. A refused or failed ask is tried again after
        `RETRY_AFTER_REFUSAL_S`. Once given, the box is left alone for `ASK_INTERVAL_S` (it's waiting on the
        kubelet, or on its login), and `stuck` still restarts it if its code goes dead. True when it wrote a code or
        the mark just now, so the scaler can nudge the box at once."""
        if not self._ours(machine_id, namespace):
            return False
        given = self._given.get(machine_id)
        if given is not None and self._clock() - given < ASK_INTERVAL_S:
            return False
        try:
            current = self._kube.enrol_code(namespace)
        except Exception as exc:
            logger.warning(
                "Machine %s: could not read the registration code for %s (%s).",
                machine_id,
                namespace,
                type(exc).__name__,
            )
            return False
        if current:
            return False  # it has a code: the kubelet's refresh, or its login, is all it waits for
        codes = self._ask(machine_id, retry_after=RETRY_AFTER_REFUSAL_S)
        if codes is None:
            return False
        if codes:
            if self._write(machine_id, namespace, codes):
                self._given[machine_id] = self._clock()
                return True
            return False
        try:  # registered already, with no mark: mark it, so its starter lets it start
            self._kube.set_enrol_code(namespace, None)
        except Exception as exc:
            logger.warning(
                "Machine %s: could not mark %s registered (%s).",
                machine_id,
                namespace,
                type(exc).__name__,
            )
            return False
        self._given[machine_id] = self._clock()
        self._cleared.add(machine_id)
        logger.info(
            "Machine %s: registered; %s marked so its starter lets it start.", machine_id, namespace
        )
        return True

    def stuck(self, machine_id: str, namespace: str, waited_s: float) -> bool:
        """A box running but not ready: when it isn't registered and Core has a code its Secret doesn't hold (its
        code went dead), write the new one and say so, so the scaler restarts it (a box reads its code at boot)."""
        if not self._ours(machine_id, namespace) or waited_s < WAIT_BEFORE_RESTART_S:
            return False
        codes = self._ask(machine_id)
        if not codes or len(codes) != 1:
            return False
        try:
            current = self._kube.enrol_code(namespace)
        except Exception as exc:
            logger.warning(
                "Machine %s: could not read the registration code for %s (%s).",
                machine_id,
                namespace,
                type(exc).__name__,
            )
            return False
        if current == codes[0]:
            return False  # it has the live code already: waiting longer is all that helps
        return self._write(machine_id, namespace, codes)

    def ready(self, machine_id: str, namespace: str) -> None:
        """A box that is up: once Core says it's registered, remove its code and mark it registered (once per
        scaler run), so its starter lets it start again next time without a code."""
        if not self._ours(machine_id, namespace) or machine_id in self._cleared:
            return
        codes = self._ask(machine_id)
        if codes is None or codes:
            return  # not asked, failed, or still holds a code: try again later
        try:
            self._kube.set_enrol_code(namespace, None)
        except Exception as exc:
            logger.warning(
                "Machine %s: could not empty the registration code for %s (%s).",
                machine_id,
                namespace,
                type(exc).__name__,
            )
            return
        self._cleared.add(machine_id)
        logger.info(
            "Machine %s: registered; registration code removed for %s.", machine_id, namespace
        )
