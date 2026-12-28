from __future__ import annotations

from pydantic import BaseModel

from switch_core.decision.routing import RoomRouting, RoutingMode

# The room's own greetings setting in its metadata: False when its agents post
# no greeting as they join (a template's `agent_greetings: false`). Absent is on.
AGENT_GREETINGS_KEY = "agent_greetings"


def room_greetings_on(metadata: dict[str, object] | None) -> bool:
    """Whether the room's own setting lets its agents greet as they join."""
    return (metadata or {}).get(AGENT_GREETINGS_KEY) is not False


class RoomMeta(BaseModel):
    room_id: str
    name: str
    bridge_id: str | None = None
    # Whether agents should post their self-join greeting in this room: off
    # when the room's collaboration bridge turns greetings off or the room
    # does (`AGENT_GREETINGS_KEY`), on otherwise.
    agent_greetings_enabled: bool = True
    channel_type: str | None = None
    # The messaging app the room is on, by its name for a reader ("Zulip",
    # "Microsoft Teams"), told to agents with each message; None for a room
    # on none, and where the meta was built without it.
    platform: str | None = None
    # Whether people on that app read a channel's threads as one
    # conversation (`messaging_platforms.threads_share_context`), so an agent
    # is handed the room's other messages; False where the meta was built
    # without it.
    threads_share_context: bool = False
    # How many agents the room holds, read with the room so a direct room's
    # "is this for its one agent?" needs no read per message. None where the
    # meta was built without it; addressing then reads the count itself.
    agent_count: int | None = None
    # The room's own routing mode (`!routing`, `decision/routing.py`), read
    # with the room from its metadata; None while it follows the defaults.
    routing_choice: RoomRouting | None = None
    # Its workspace's default routing mode, read with the room; None while
    # the workspace follows the server's.
    workspace_default_routing: RoutingMode | None = None
    # The agent that gets what auto-route could not decide because the
    # decision service failed (`!auto-route fallback`), if any.
    auto_route_fallback_agent_id: str | None = None
    # `{agent_id, body}`: what that agent says as it joins, in place of its
    # usual greeting (a Switch Console chat's opening message).
    agent_greeting: dict[str, str] | None = None
    # A chat started in Switch Console, where an agent arrives without its
    # join line: the console shows who joined.
    console_chat: bool = False
