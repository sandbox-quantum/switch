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

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from switch_core.management.advanced_config import validate_advanced_config

MAX_ROOM_INSTRUCTIONS_BYTES = 8 * 1024

# Advanced settings a room cannot change: each widens what the agent may do
# (its permission mode, the tools it may use, an isolated copy to work in, the
# web) rather than how it answers, and stays the definition's.
ROOM_REFUSED_ADVANCED_KEYS = frozenset(
    {"permissionMode", "tools", "disallowedTools", "isolation", "webSearch"}
)


class RoomAgentSettings(BaseModel):
    """What an agent runs with in one room in place of its definition's.

    A field left out (None, or an empty `advanced_config`) is the
    definition's. `advanced_config` is merged over the definition's, key by
    key; `instructions` are added after the definition's."""

    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    advanced_config: dict[str, Any] = {}
    instructions: str | None = None

    @field_validator("model", "instructions")
    @classmethod
    def _blank_is_unset(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None

    @field_validator("instructions")
    @classmethod
    def _instructions_fit(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode()) > MAX_ROOM_INSTRUCTIONS_BYTES:
            raise ValueError(
                f"room instructions must be at most {MAX_ROOM_INSTRUCTIONS_BYTES} bytes"
            )
        return value

    @field_validator("advanced_config")
    @classmethod
    def _no_widening_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        refused = sorted(set(value) & ROOM_REFUSED_ADVANCED_KEYS)
        if refused:
            raise ValueError(
                f"{', '.join(refused)} cannot be set for one room: "
                "it changes what the agent may do, so it is set for the agent everywhere"
            )
        return value

    def is_empty(self) -> bool:
        return (
            self.model is None
            and not self.advanced_config
            and self.instructions is None
        )

    def stored(self) -> dict[str, Any] | None:
        """The settings as `room_agents.settings` holds them; None when there
        are none, so the agent runs in the room as defined."""
        if self.is_empty():
            return None
        return self.model_dump(exclude_defaults=True)

    def check_for(self, provider: str) -> None:
        """Raise ValueError when the agent's provider does not take
        `advanced_config` as given."""
        validate_advanced_config(provider, self.advanced_config)


def merged_settings(
    current: dict[str, Any] | None, change: RoomAgentSettings
) -> RoomAgentSettings:
    """`current` with `change` applied: each field `change` sets replaces the
    current one, and its advanced settings are merged over the current ones.
    An advanced setting is taken out by `unset_advanced`, not here."""
    base = RoomAgentSettings.model_validate(current or {})
    return RoomAgentSettings(
        model=change.model if change.model is not None else base.model,
        advanced_config={**base.advanced_config, **change.advanced_config},
        instructions=(
            change.instructions
            if change.instructions is not None
            else base.instructions
        ),
    )


def describe(settings: dict[str, Any] | None) -> str:
    """One line saying what an agent runs with in a room, for a person."""
    if not settings:
        return "its own settings (nothing changed for this room)"
    parsed = RoomAgentSettings.model_validate(settings)
    parts = []
    if parsed.model is not None:
        parts.append(f"model {parsed.model}")
    for key, value in parsed.advanced_config.items():
        parts.append(f"{key} {value}")
    if parsed.instructions is not None:
        parts.append("extra instructions for this room")
    return ", ".join(parts)
