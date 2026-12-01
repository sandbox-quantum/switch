"""Keep-warm: a minimal call to the default backend whenever it has been idle
for the interval (DECISION_KEEPWARM_S), so the first decision after a quiet
spell is not slow.

The call goes through the same `ask` path as a decision (same client,
connection pool and credentials) but not through /decide: it writes no
`decide` line, and switch-core never sees it. It is counted under its own
metric (`decision.keepwarm`), never as a decision.
"""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable

from switch_decision.backends import InvalidChoiceError, ModelServerError
from switch_decision.models import Agent, DecideRequest, Incoming, Room
from switch_decision.otlp_metrics import MetricRecorder

logger = logging.getLogger("switch_decision")

# One agent, one line: the smallest request the letter prompt asks (one
# output token). It names no person and carries no room content.
KEEPWARM_REQUEST = DecideRequest(
    room=Room(name="keep-warm"),
    message=Incoming(sender="keep-warm", text="Is anyone there?"),
    agents=[Agent(name="keep-warm", description="Answers keep-warm calls.")],
)

WARNING_INTERVAL_S = 60.0


class LastCall:
    """When the default backend was last called, by a decision or keep-warm."""

    def __init__(self) -> None:
        self.at = time.monotonic()

    def touch(self) -> None:
        self.at = time.monotonic()


async def keep_warm(
    call: Callable[[], Awaitable[object]],
    interval_s: float,
    deadline_s: float,
    last: LastCall,
    recorder: MetricRecorder,
) -> None:
    """Forever: wait until the default backend has been idle `interval_s`,
    then call it once, bounded by `deadline_s`. A failure is a warning, at
    most one a minute (with the count of those not logged), and never stops
    the loop."""
    warned_at = -math.inf
    unlogged = 0
    while True:
        idle = time.monotonic() - last.at
        if idle < interval_s:
            await asyncio.sleep(interval_s - idle)
            continue
        last.touch()
        started = time.monotonic()
        error: str | None = None
        try:
            await asyncio.wait_for(call(), deadline_s)
            outcome = "ok"
        except InvalidChoiceError:
            # The backend answered; the answer does not matter.
            outcome = "ok"
        except ModelServerError as exc:
            outcome, error = exc.kind, exc.log_text
        except TimeoutError:
            outcome, error = "deadline", f"no answer within {deadline_s:g}s"
        except Exception as exc:
            outcome, error = "error", f"{type(exc).__name__}: {exc}"
        finally:
            last.touch()
        latency_ms = int((time.monotonic() - started) * 1000)
        recorder.add("decision.keepwarm", 1, outcome=outcome)
        if error is None:
            logger.debug("keep-warm call answered latency_ms=%d", latency_ms)
            continue
        now = time.monotonic()
        if now - warned_at < WARNING_INTERVAL_S:
            unlogged += 1
            continue
        logger.warning(
            "keep-warm call failed outcome=%s latency_ms=%d error=%s "
            "failures_not_logged=%d; decisions are not affected",
            outcome,
            latency_ms,
            error,
            unlogged,
        )
        warned_at, unlogged = now, 0
