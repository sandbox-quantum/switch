"""How much one chat bridge takes in from its platform: the files of one
message, the downloads it runs at once, and, where an operator sets them, the
people and the rooms it makes on its own.

The defaults here are `SwitchConfig`'s, and what a `CollaborationCore` holds
until its lifecycle hands it the configured ones."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

DEFAULT_FILES_PER_MESSAGE = 10
DEFAULT_DOWNLOADS_AT_ONCE = 4


@dataclass(frozen=True)
class InboundLimits:
    files_per_message: int
    downloads_at_once: int
    # None: no limit.
    people_max: int | None
    auto_rooms_max: int | None

    @classmethod
    def from_config(cls, config: SwitchConfig) -> InboundLimits:
        return cls(
            files_per_message=config.bridge_inbound_files_max,
            downloads_at_once=config.bridge_inbound_downloads_max,
            people_max=config.bridge_people_max,
            auto_rooms_max=config.bridge_auto_rooms_max,
        )


DEFAULT_INBOUND_LIMITS = InboundLimits(
    files_per_message=DEFAULT_FILES_PER_MESSAGE,
    downloads_at_once=DEFAULT_DOWNLOADS_AT_ONCE,
    people_max=None,
    auto_rooms_max=None,
)


class BridgeLimitReached(Exception):
    """A bridge at a limit its operator set (`InboundLimits.people_max`,
    `auto_rooms_max`), in words for the channel it is told in."""
