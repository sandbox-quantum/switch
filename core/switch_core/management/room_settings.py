"""A managed agent's own settings in one room.

An agent can run differently in one room than its definition says: another
model, advanced configuration merged over the definition's (a higher effort,
say), and instructions added to the definition's. Everything else — provider,
working directory, approval mode, the tools it may use — is the agent's
everywhere, because changing it changes what the agent can reach, not how it
answers. The settings live on the agent's membership of the room
(`room_agents.settings`) and go with it.

The machine running the agent gets them with its assignment, by room
(`assignment_entry`), and applies them to that room's conversation when it
starts; a change restarts that conversation once it is idle, as a change to
the definition does.
"""

from __future__ import annotations

from switch_core.management.advanced_config import validate_advanced_config
from switch_core.room_agent_settings import (
    MAX_ROOM_INSTRUCTIONS_BYTES,
    ROOM_REFUSED_ADVANCED_KEYS,
    AdvertisedModel,
    describe,
    merged_direct_settings,
    merged_settings,
)
from switch_core.room_agent_settings import (
    RoomAgentSettings as _CoreRoomAgentSettings,
)


class RoomAgentSettings(_CoreRoomAgentSettings):
    """Managed-agent room settings with provider advanced-config validation."""

    def check_for(self, provider: str) -> None:
        """Raise ValueError when the managed agent's provider does not take
        `advanced_config` as given or when a room tries to switch provider."""
        if self.provider is not None:
            raise ValueError(
                "provider cannot be set for one room on a managed agent: "
                "it changes what the agent may do, so it is set for the agent everywhere"
            )
        validate_advanced_config(provider, self.advanced_config)


__all__ = [
    "AdvertisedModel",
    "MAX_ROOM_INSTRUCTIONS_BYTES",
    "ROOM_REFUSED_ADVANCED_KEYS",
    "RoomAgentSettings",
    "describe",
    "merged_direct_settings",
    "merged_settings",
]
