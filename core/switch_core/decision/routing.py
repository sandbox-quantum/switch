"""A room's routing mode: what happens to a person's message that tags nobody.

Each room has one mode:

- `auto_route`: the decision service picks the agent, or nobody
  (`delivery/decision.py`). Channel follow-ups and the one-to-one rule still
  apply first; thread follow-ups do not, since the service reads the thread.
- `follow_ups`: the follow-the-conversation rules (`delivery/conversation.py`),
  thread and channel follow-ups, and the one-to-one rule.
- `mentions_only`: nobody. Only a message that tags an agent reaches it.
- `one_agent`: the named agent receives every such message, and the decision
  service is not asked.

The room's own choice is the `routing` key in its metadata,
`{"mode": ..., "agent_id": ...}` (`agent_id` only for `one_agent`). A room
without one follows its workspace's default (`decision_settings.default_routing`),
and a workspace without one follows the server's (`DECISION_DEFAULT_ROUTING`).
It is resolved when read, so a change to a default reaches every room that
never chose. Neither default can be `one_agent`, which names an agent of one
room.

An `auto_route` room acts as `follow_ups` wherever auto-route cannot act: the
server does not route by decision, the workspace has no decision backend, or
the operator's kill switch or the breaker has paused decisions
(`decision/gate.py`). Its mode is still reported as `auto_route`.

Before this key, three switches held the same settings: `auto_route_on`
(three states), `follow_ups_off` and `main_agent_id`. A migration maps them
to `routing` (revision `3f7ef60b3c12`), and for one release a room without
`routing` is still read from them (`legacy_routing_in`), and every write of
`routing` writes them to match, so a release from before it reads the same
mode during a rolling deploy or after a rollback.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

logger = logging.getLogger(__name__)

# The key in a room's `metadata` holding its own routing choice.
ROUTING_KEY = "routing"

# The switches `routing` replaced, read for one release where a room has no
# `routing` and written to match it (see the module docstring).
FOLLOW_UPS_OFF_KEY = "follow_ups_off"
MAIN_AGENT_KEY = "main_agent_id"
AUTO_ROUTE_ON_KEY = "auto_route_on"
LEGACY_KEYS: tuple[str, ...] = (AUTO_ROUTE_ON_KEY, FOLLOW_UPS_OFF_KEY, MAIN_AGENT_KEY)


class RoutingMode(StrEnum):
    AUTO_ROUTE = "auto_route"
    FOLLOW_UPS = "follow_ups"
    MENTIONS_ONLY = "mentions_only"
    ONE_AGENT = "one_agent"


# The modes a workspace or the server may default to: every mode but
# `one_agent`, which names an agent in one room.
DEFAULT_MODES: frozenset[RoutingMode] = frozenset(
    {RoutingMode.AUTO_ROUTE, RoutingMode.FOLLOW_UPS, RoutingMode.MENTIONS_ONLY}
)

# How people are told each mode, in replies, the room detail and the docs.
MODE_LABELS: Mapping[RoutingMode, str] = {
    RoutingMode.AUTO_ROUTE: "Auto-route",
    RoutingMode.FOLLOW_UPS: "Follow-ups",
    RoutingMode.MENTIONS_ONLY: "Mentions only",
    RoutingMode.ONE_AGENT: "One agent",
}

RoutingSource = Literal["own", "workspace_default", "server_default"]


@dataclass(frozen=True)
class RoomRouting:
    """A room's own choice: a mode, and for `one_agent` the agent's id."""

    mode: RoutingMode
    agent_id: str | None

    def __post_init__(self) -> None:
        if (self.mode is RoutingMode.ONE_AGENT) != (self.agent_id is not None):
            raise ValueError(
                f"routing mode {self.mode.value} "
                + ("needs an agent" if self.agent_id is None else "takes no agent")
            )


@dataclass(frozen=True)
class ResolvedRouting:
    """The mode a room follows, its agent for `one_agent`, and where the mode
    comes from: the room's own choice, its workspace's default, or the
    server's."""

    mode: RoutingMode
    agent_id: str | None
    source: RoutingSource


def parse_default(value: object) -> RoutingMode | None:
    """A stored or configured default mode; None for none set. A value that
    is not a default mode (one a newer release wrote) is logged and read as
    none, so the next default down applies."""
    if value is None:
        return None
    try:
        mode = RoutingMode(str(value))
    except ValueError:
        mode = None
    if mode is None or mode not in DEFAULT_MODES:
        logger.warning(
            "Ignoring the default routing mode %r, which this release does not "
            "know as a default; the next default down applies",
            str(value)[:40],
        )
        return None
    return mode


def _parse_choice(raw: object) -> RoomRouting | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        mode = RoutingMode(str(raw.get("mode")))
    except ValueError:
        return None
    agent_id = raw.get("agent_id")
    if mode is RoutingMode.ONE_AGENT:
        if not isinstance(agent_id, str) or not agent_id:
            return None
        return RoomRouting(mode, agent_id)
    return RoomRouting(mode, None)


def legacy_routing_in(metadata: Mapping[str, object] | None) -> RoomRouting | None:
    """The mode the switches `routing` replaced amount to, as the migration
    maps them: an assigned agent is `one_agent`; auto-route turned on is
    `auto_route`; turned off is `follow_ups`, or `mentions_only` where
    follow-ups were off too; no auto-route choice is no choice."""
    meta = metadata or {}
    main_agent = meta.get(MAIN_AGENT_KEY)
    if isinstance(main_agent, str) and main_agent:
        return RoomRouting(RoutingMode.ONE_AGENT, main_agent)
    auto_route = meta.get(AUTO_ROUTE_ON_KEY)
    if auto_route is True:
        return RoomRouting(RoutingMode.AUTO_ROUTE, None)
    if auto_route is False:
        if meta.get(FOLLOW_UPS_OFF_KEY) is True:
            return RoomRouting(RoutingMode.MENTIONS_ONLY, None)
        return RoomRouting(RoutingMode.FOLLOW_UPS, None)
    return None


def room_routing_in(metadata: Mapping[str, object] | None) -> RoomRouting | None:
    """The room's own choice, from its metadata; None when it follows the
    defaults. A `routing` value this release cannot read is logged and the
    room read from the older switches, as one that never chose would be."""
    meta = metadata or {}
    raw = meta.get(ROUTING_KEY)
    if raw is not None:
        choice = _parse_choice(raw)
        if choice is not None:
            return choice
        logger.warning(
            "A room's routing %r is not one this release can read; it follows "
            "its older settings or the defaults until someone sets it again",
            str(raw)[:80],
        )
    return legacy_routing_in(meta)


def resolve_choice(
    own: RoomRouting | None,
    workspace_default: RoutingMode | None,
    server_default: RoutingMode,
) -> ResolvedRouting:
    """The mode a room with choice `own` follows."""
    if own is not None:
        return ResolvedRouting(own.mode, own.agent_id, "own")
    if workspace_default is not None:
        return ResolvedRouting(workspace_default, None, "workspace_default")
    return ResolvedRouting(server_default, None, "server_default")


def resolve_routing(
    room_meta: Mapping[str, object] | None,
    workspace_default: RoutingMode | None,
    server_default: RoutingMode,
) -> ResolvedRouting:
    """The mode a room whose metadata is `room_meta` follows: its own choice,
    else its workspace's default, else the server's."""
    return resolve_choice(room_routing_in(room_meta), workspace_default, server_default)


def routing_metadata(choice: RoomRouting | None) -> dict[str, object | None]:
    """The metadata keys that record `choice` (None: follow the defaults), a
    None value meaning the key is removed: `routing`, and the older switches
    set to match for a release that reads only those."""
    if choice is None:
        return {ROUTING_KEY: None, **dict.fromkeys(LEGACY_KEYS)}
    legacy: dict[str, object | None] = {
        AUTO_ROUTE_ON_KEY: choice.mode is RoutingMode.AUTO_ROUTE,
        FOLLOW_UPS_OFF_KEY: True if choice.mode is RoutingMode.MENTIONS_ONLY else None,
        MAIN_AGENT_KEY: choice.agent_id,
    }
    return {
        ROUTING_KEY: {"mode": choice.mode.value, "agent_id": choice.agent_id},
        **legacy,
    }
