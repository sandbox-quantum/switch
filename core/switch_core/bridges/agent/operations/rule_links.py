"""`suggest_agent_rule`: a link that opens an agent's settings with a rule
filled in.

No agent can widen who may talk to an agent by itself, and none can change
its own addressing at all: that is the owner's to decide. What an agent can
do is hand the owner the change ready to save. The link this builds opens the
agent's settings, in Switch Console or on the web dashboard, with the rule as
a draft. Building it here, from names, means the link an agent posts is one
Switch reads: a hand-written one that names nobody, or an id that does not
exist, is not a link at all, and opens nothing.
"""

from __future__ import annotations

from typing import Any

from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.deeplinks import agent_rule_link


@operation
async def suggest_agent_rule(
    agent_name: str,
    user_names: list[str] | None = None,
    agent_names: list[str] | None = None,
    anyone: bool = False,
    room_ids: list[str] | None = None,
    room_groups: list[str] | None = None,
) -> dict[str, Any]:
    """Build a link that lets an agent's owner allow more people or agents
    to talk to it.

    Use it when someone asks for that, for you or for another agent. It
    changes nothing: the link opens the agent's settings, in Switch Console
    or on the web dashboard, with the rule filled in as a draft, and only the
    agent's owner can save it. Post `link` as a Markdown link in words they
    would say, and tell them nothing changes until they press Save.

    Args:
        agent_name: The agent the rule is for; your own name for yourself.
        user_names: People to let in, by their username on the chat app.
        agent_names: Agents to let in, by name.
        anyone: Let in anyone, person or agent, in the rooms or room groups
            given; name nobody with it.
        room_ids: The rooms the rule is for.
        room_groups: The room groups the rule is for, each by path, name or
            id as `list_room_groups` gives them.

    Give rooms or room groups, not both (make a link for each); neither
    means every room, which `anyone` cannot have: anyone in every room is
    the agent's "Anyone" setting.

    Returns:
        {link, agent_id}. A name, room or group that does not exist, or a
        rule that says nobody, is refused with the reason and no link.
        Usernames are not checked here: the settings page says so when it
        knows none, or several, by that name.
    """
    get_agent_id()
    protocol = get_protocol()
    allowed = list(dict.fromkeys(agent_names or []))
    rooms = list(dict.fromkeys(room_ids or []))
    async with protocol.session_factory() as session:
        found = {
            agent.name: agent.id
            for agent in await protocol.agent_store.get_by_names(
                session, list(dict.fromkeys([agent_name, *allowed]))
            )
        }
        missing_rooms = [
            room_id
            for room_id in rooms
            if await protocol.room_store.get(session, room_id) is None
        ]
        groups = [
            await protocol.room_group_store.resolve(session, group)
            for group in room_groups or []
        ]
    missing = [name for name in [agent_name, *allowed] if name not in found]
    if missing:
        raise ValueError(
            f"No agent is called {', '.join(dict.fromkeys(missing))}. "
            "list_agents shows the ones that exist."
        )
    if missing_rooms:
        raise ValueError(
            f"No room has the id {', '.join(missing_rooms)}. "
            "list_all_rooms shows the rooms and their ids."
        )
    link = agent_rule_link(
        found[agent_name],
        users=[],
        usernames=list(dict.fromkeys(user_names or [])),
        agents=[found[name] for name in allowed],
        anyone=anyone,
        rooms=rooms,
        room_groups=list(dict.fromkeys(groups)),
    )
    return {"link": link.switchdash_url, "agent_id": found[agent_name]}
