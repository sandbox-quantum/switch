"""Whether auto-route may ask the decision service right now.

STUB, to be replaced at integration by the real gate (the operator's kill
switch and the per-process breaker). It has the real gate's interface and
always allows decisions, so the router's routing-mode code can call it.
"""

from __future__ import annotations

from typing import Literal


class DecisionGate:
    """One per process. While it refuses, Auto-route rooms act as Follow-ups
    and no decision is requested."""

    def allows_decisions(self) -> bool:
        return True

    def record_success(self) -> None:
        return None

    def record_failure(self) -> None:
        return None

    @property
    def state(self) -> Literal["closed", "open", "half_open"]:
        return "closed"

    @property
    def killswitch_off(self) -> bool:
        return False
