"""Whether auto-route may ask the decision service at all, right now: the
operator's kill switch and this process's breaker. While either refuses, an
auto-route room behaves as a follow-ups room, and no decision is requested.

**The kill switch** is a server-wide setting the operator turns off and on
with `switch-auto-route` (`auto_route_admin.py`), stored in `server_settings`
under `auto_route_disabled`. The command announces the change on the signal
bus (`auto_route.changed`), and every process re-reads the row on hearing it,
on reconnecting, and every `KILLSWITCH_RECHECK_SECONDS` in case the signal was
missed, so a change reaches every replica within about ten seconds, with no
restart. Room settings are untouched: turning it back on restores auto-route
wherever it was on.

**The breaker** is per process. After `DECISION_BREAKER_FAILURES` decisions in
a row get no usable answer from the server's decision service, it opens for
`DECISION_BREAKER_COOLOFF_S`: messages follow the follow-up rules at once
instead of waiting out a timeout, and no "auto-route is unavailable" notice
is posted. Once the cool-off has passed it is half-open: the next decision is
let through as a trial; an answer closes it, a failure opens it again for
another cool-off. A trial that never reports back (its message was settled
without asking, say) is given up after `TRIAL_LEASE_SECONDS`, and the next
decision becomes the trial. A workspace's own endpoint failing does not count:
the breaker is about the server's service, not one workspace's.

Both are reported as gauges (`switch.decision.killswitch_off`,
`switch.decision.breaker_open`), and each change of state is logged with its
reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, Literal

from switch_core.db.stores.server_settings_store import (
    AUTO_ROUTE_NEVER_SET,
    AutoRouteSwitch,
    ServerSettingsStore,
)
from switch_core.observability.catalogue import (
    DECISION_BREAKER_OPEN,
    DECISION_KILLSWITCH_OFF,
)
from switch_core.observability.metrics import GaugeReading
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.config import SwitchConfig
    from switch_core.signals import SignalBus

logger = logging.getLogger(__name__)

BreakerState = Literal["closed", "open", "half_open"]

AUTO_ROUTE_CHANGED_SIGNAL = "auto_route.changed"

# How often every process re-reads the kill switch, so a missed signal costs
# at most this long.
KILLSWITCH_RECHECK_SECONDS = 10.0

# How long a half-open breaker waits for its trial decision to report back
# before letting another through: well past one decision's timeout.
TRIAL_LEASE_SECONDS = 60.0


class DecisionGate:
    """One per process, shared by the router's routing (`allows_decisions`)
    and its decisions (`may_ask`, `record_success`, `record_failure`)."""

    def __init__(
        self,
        *,
        breaker_failures: int,
        breaker_cooloff_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        if breaker_failures < 1:
            raise ValueError(
                f"breaker_failures must be at least 1, got {breaker_failures}"
            )
        if breaker_cooloff_seconds <= 0:
            raise ValueError(
                f"breaker_cooloff_seconds must be positive, got {breaker_cooloff_seconds}"
            )
        self._failures_to_open = breaker_failures
        self._cooloff_seconds = breaker_cooloff_seconds
        self._clock = clock
        # The reasons of the failures in a row so far, newest last.
        self._failures: deque[str] = deque(maxlen=breaker_failures)
        self._opened_at: float | None = None
        self._trial_started_at: float | None = None
        self._killswitch = AUTO_ROUTE_NEVER_SET

    @classmethod
    def from_config(cls, config: SwitchConfig) -> DecisionGate:
        return cls(
            breaker_failures=config.decision_breaker_failures,
            breaker_cooloff_seconds=config.decision_breaker_cooloff_s,
            clock=time.monotonic,
        )

    # ── What the router asks ────────────────────────────────────────────────

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return "closed"
        if self._clock() - self._opened_at < self._cooloff_seconds:
            return "open"
        return "half_open"

    @property
    def killswitch_off(self) -> bool:
        """Whether the operator has turned auto-route off server-wide."""
        return self._killswitch.disabled

    @property
    def killswitch(self) -> AutoRouteSwitch:
        return self._killswitch

    def allows_decisions(self) -> bool:
        """Whether an auto-route room routes by decision now. False while the
        kill switch is off, the breaker is open, or a half-open breaker's
        trial is out: the room then behaves as a follow-ups room. Changes
        nothing, so it may be asked as often as the router likes."""
        if self.killswitch_off:
            return False
        state = self.state
        if state == "closed":
            return True
        if state == "open":
            return False
        return not self._trial_outstanding()

    def may_ask(self) -> bool:
        """Asked just before a decision is requested, for a message queued
        while decisions were allowed. False if the kill switch went off or the
        breaker opened meanwhile. In a half-open breaker the first caller
        takes the trial, and the rest are refused until it reports back."""
        if self.killswitch_off:
            return False
        state = self.state
        if state == "closed":
            return True
        if state == "open" or self._trial_outstanding():
            return False
        self._trial_started_at = self._clock()
        logger.warning(
            "Decision breaker half-open: the cool-off of %.0fs has passed, so one "
            "decision is tried; an answer closes the breaker",
            self._cooloff_seconds,
        )
        return True

    def refusal(self) -> str:
        """Why `may_ask` refused, for the message's decision record."""
        if self.killswitch_off:
            reason = self._killswitch.reason
            return "the operator turned auto-route off" + (
                f" ({reason})" if reason else ""
            )
        if self.state == "half_open":
            return "the decision breaker is half-open and another decision is its trial"
        return "the decision breaker is open after repeated failures"

    def record_success(self) -> None:
        """The server's decision service gave a usable answer."""
        if self._opened_at is not None:
            logger.warning(
                "Decision breaker closed: the decision service answered again"
            )
        self._failures.clear()
        self._opened_at = None
        self._trial_started_at = None

    def record_failure(self, reason: str) -> None:
        """The server's decision service gave no usable answer; `reason` is
        the failure's (`timeout`, `unreachable`, ...), for the log line."""
        state = self.state
        if state == "open":
            # A decision asked before the breaker opened, failing after it.
            return
        now = self._clock()
        if state == "half_open":
            self._opened_at = now
            self._trial_started_at = None
            logger.warning(
                "Decision breaker re-opened: the trial decision failed (%s); auto-route "
                "rooms follow the follow-up rules for another %.0fs",
                reason,
                self._cooloff_seconds,
            )
            return
        self._failures.append(reason)
        if len(self._failures) < self._failures_to_open:
            return
        self._opened_at = now
        self._trial_started_at = None
        logger.warning(
            "Decision breaker opened: %d decisions in a row got no usable answer "
            "(%s); auto-route rooms follow the follow-up rules, with no notice and "
            "no decision requested, for %.0fs",
            len(self._failures),
            ", ".join(self._failures),
            self._cooloff_seconds,
        )
        self._failures.clear()

    def _trial_outstanding(self) -> bool:
        started = self._trial_started_at
        return started is not None and self._clock() - started < TRIAL_LEASE_SECONDS

    # ── The kill switch, as read from the database ─────────────────────────

    def apply_killswitch(self, switch: AutoRouteSwitch) -> None:
        """Take the operator's switch as last read, logging a change."""
        before = self._killswitch
        self._killswitch = switch
        if switch.disabled == before.disabled:
            return
        if switch.disabled:
            logger.warning(
                "Auto-route is turned off server-wide by the operator%s: auto-route "
                "rooms follow the follow-up rules and no decision is requested",
                f" ({switch.reason})" if switch.reason else "",
            )
        else:
            logger.warning(
                "Auto-route is back on server-wide: the operator turned it on again%s",
                f" ({switch.reason})" if switch.reason else "",
            )

    # ── Metrics ───────────────────────────────────────────────────────────

    def readings(self) -> Iterator[GaugeReading]:
        yield GaugeReading(
            DECISION_BREAKER_OPEN, 0.0 if self.state == "closed" else 1.0, {}
        )
        yield GaugeReading(
            DECISION_KILLSWITCH_OFF, 1.0 if self.killswitch_off else 0.0, {}
        )


class KillSwitchWatcher:
    """Keeps a gate's kill switch in step with `server_settings`: read at
    boot, again on each `auto_route.changed` signal and on reconnecting, and
    every `recheck_seconds` once started, whatever happens."""

    def __init__(
        self,
        *,
        gate: DecisionGate,
        session_factory: async_sessionmaker[AsyncSession],
        bus: SignalBus,
        recheck_seconds: float,
    ) -> None:
        self._gate = gate
        self._session_factory = session_factory
        self._store = ServerSettingsStore()
        self._recheck_seconds = recheck_seconds
        self._task: asyncio.Task[None] | None = None
        self._owed = bus.pending_work("auto-route switch", self._read_key)
        bus.handle(AUTO_ROUTE_CHANGED_SIGNAL, self._on_changed)
        bus.on_resync(self.read)

    async def read(self) -> None:
        """Read the switch and apply it to the gate."""
        with no_tenant():
            async with self._session_factory() as session:
                switch = await self._store.auto_route(session)
        self._gate.apply_killswitch(switch)

    def start(self) -> None:
        """Keep re-reading the switch every `recheck_seconds`. The server
        reads it once (`read`) before anything is routed, and a first read
        that fails stops the boot: a server must not route by decision while
        the operator may have turned it off."""
        self._task = asyncio.create_task(self._recheck_forever(), name="killswitch")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def _on_changed(self, _signal: dict[str, Any]) -> None:
        self._owed.add(AUTO_ROUTE_CHANGED_SIGNAL)

    async def _read_key(self, _key: str) -> None:
        await self.read()

    async def _recheck_forever(self) -> None:
        while True:
            await asyncio.sleep(self._recheck_seconds)
            try:
                await self.read()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Could not re-read the operator's auto-route switch; the last "
                    "value read (%s) stands until a read succeeds",
                    "off" if self._gate.killswitch_off else "on",
                    exc_info=True,
                )
