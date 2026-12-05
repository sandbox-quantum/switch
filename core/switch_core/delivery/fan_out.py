"""How far one message may reach: how many agents it may name, and how many
messages in a row agents may name one another in a room with no person
writing (`MessageRouter.store`).

Both are refused before the row is written, with a reason its sender can act
on, as a message too long is (`send_limits.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from switch_core.delivery.send_limits import MessageRefused

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig


class ReachRefused(MessageRefused):
    """A message Switch will not write for whom it would reach."""


class TooManyAddressed(ReachRefused):
    reason = "too_many_addressed"

    def __init__(self, named: int, most: int) -> None:
        super().__init__(
            f"This message names {named} agents, and Switch takes at most {most} "
            "in one message. Address fewer, or split it into several."
        )


class AgentTurnsHeld(ReachRefused):
    reason = "agent_turns"

    def __init__(self, most: int) -> None:
        super().__init__(agent_turns_reached(most))


def agent_turns_reached(most: int) -> str:
    return (
        f"Agents have named one another in {most} messages in a row in this room "
        "with no person writing. A message from an agent that names an agent "
        "waits for a person to write here first."
    )


@dataclass(frozen=True)
class FanOutLimits:
    """`max_addressed` agents named by one message; `agent_turns` messages in
    a row in which agents name agents, 0 for no bound."""

    max_addressed: int
    agent_turns: int

    @classmethod
    def from_config(cls, config: SwitchConfig) -> FanOutLimits:
        return cls(
            max_addressed=config.message_max_addressed_agents,
            agent_turns=config.agent_turns_without_person,
        )
