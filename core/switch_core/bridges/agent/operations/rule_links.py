"""Letting more people or agents talk to an agent: `request_agent_rule` and
`suggest_agent_rule`.

No agent can widen who may talk to an agent by itself: that is the owner's
to decide. An agent can ask. `request_agent_rule` posts the rule in the room
for the owner to approve there, the way a service grant is; an agent may ask
it for itself, and for another of its owner's agents with "can manage
agents". `suggest_agent_rule` builds a link that opens the agent's settings,
in Switch Console or on the web dashboard, with the rule as a draft, for an
owner who is not in the room or wants to change the rule first. Both add one
rule to the ones the agent has; neither replaces them.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select

from switch_core.addressing import ANY, AddressingRule, parse_policy
from switch_core.bridges.agent.agent_change_requests import (
    hold_addressing_rule,
    owner_of,
)
from switch_core.bridges.agent.operations.agent_management import permitted_to_manage
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.bridges.agent.registration_bootstrap import is_bootstrap_owner
from switch_core.db.models import Agent, ExternalUser, TenantMember, User
from switch_core.db.stores.room_group_store import group_path, resolve_group_reference
from switch_core.deeplinks import ConsoleLink, agent_rule_link
from switch_core.tenant_context import current_tenant_id, tenant_scope


@dataclass(frozen=True)
class _Named:
    """Something a rule names: its id, and what to call it in words."""

    id: str
    label: str


@dataclass(frozen=True)
class _Rule:
    """A rule as an agent asked for it, with every name found."""

    agent: _Named
    agents: list[_Named]
    anyone: bool
    rooms: list[_Named]
    room_groups: list[_Named]

    def link(self, *, users: list[str], usernames: list[str]) -> ConsoleLink:
        """The rule's link, which is also the check that it is one Switch
        reads: ValueError, with the reason, when it is not."""
        return agent_rule_link(
            self.agent.id,
            users=users,
            usernames=usernames,
            agents=[agent.id for agent in self.agents],
            anyone=self.anyone,
            rooms=[room.id for room in self.rooms],
            room_groups=[group.id for group in self.room_groups],
        )

    @property
    def where(self) -> str:
        if self.rooms:
            return "in " + ", ".join(room.label for room in self.rooms)
        if self.room_groups:
            return "in the rooms of " + ", ".join(g.label for g in self.room_groups)
        return "in every room"


def _unique(values: list[str] | None) -> list[str]:
    return list(dict.fromkeys(values or []))


def _in_tenant(row: Any, tenant_id: str | None) -> bool:
    row_tenant = getattr(row, "tenant_id", None)
    return tenant_id is None or row_tenant is None or row_tenant == tenant_id


async def _resolve(
    agent_name: str,
    agent_names: list[str] | None,
    anyone: bool,
    room_ids: list[str] | None,
    room_groups: list[str] | None,
) -> _Rule:
    protocol = get_protocol()
    allowed = _unique(agent_names)
    async with protocol.session_factory() as session:
        tenant_id = current_tenant_id()
        if tenant_id is None:
            caller = await protocol.agent_store.get(session, get_agent_id())
            if caller is not None:
                tenant_id = caller.tenant_id
        matched_agents = await protocol.agent_store.get_by_names(
            session, _unique([agent_name, *allowed])
        )
        found = {
            agent.name: agent.id
            for agent in matched_agents
            if _in_tenant(agent, tenant_id)
        }
        if agent_name not in found:
            for agent in matched_agents:
                if agent.name == agent_name:
                    found[agent.name] = agent.id
                    break
        rooms = {
            room_id: (
                room
                if (room := await protocol.room_store.get(session, room_id)) is not None
                and _in_tenant(room, tenant_id)
                else None
            )
            for room_id in _unique(room_ids)
        }
        raw_groups = await protocol.room_group_store.get_all(session)
        all_groups = {
            group.id: group for group in raw_groups if _in_tenant(group, tenant_id)
        }
        group_ids = _unique(
            [
                resolve_group_reference(list(all_groups.values()), group)
                if len(all_groups) != len(raw_groups)
                else await protocol.room_group_store.resolve(session, group)
                for group in room_groups or []
            ]
        )
    missing = [name for name in [agent_name, *allowed] if name not in found]
    if missing:
        raise ValueError(
            f"No agent is called {', '.join(dict.fromkeys(missing))}. "
            "list_agents shows the ones that exist."
        )
    missing_rooms = [room_id for room_id, room in rooms.items() if room is None]
    if missing_rooms:
        raise ValueError(
            f"No room has the id {', '.join(missing_rooms)}. "
            "list_all_rooms shows the rooms and their ids."
        )
    return _Rule(
        agent=_Named(found[agent_name], agent_name),
        agents=[_Named(found[name], name) for name in allowed],
        anyone=anyone,
        rooms=[
            _Named(room_id, room.name)
            for room_id, room in rooms.items()
            if room is not None
        ],
        room_groups=[
            _Named(group_id, group_path(all_groups[group_id], all_groups))
            for group_id in group_ids
        ],
    )


async def _rule_target(
    caller_id: str, agent_name: str, agent_id: str
) -> tuple[User, Agent]:
    protocol = get_protocol()
    if agent_id == caller_id:
        owner = await owner_of(protocol, caller_id)
        tenant_id = current_tenant_id()
    else:
        caller_tenant = current_tenant_id()
        if caller_tenant is None:
            async with protocol.session_factory() as session:
                caller = await protocol.agent_store.get(session, caller_id)
            if caller is not None:
                caller_tenant = caller.tenant_id
        scope = (
            tenant_scope(caller_tenant)
            if current_tenant_id() is None and caller_tenant is not None
            else contextlib.nullcontext()
        )
        with scope:
            permitted = await permitted_to_manage()
        owner = (
            await owner_of(protocol, caller_id)
            if permitted is None
            else permitted.owner
        )
        tenant_id = getattr(permitted, "tenant_id", None) or caller_tenant
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
        if tenant_id is None:
            caller = await protocol.agent_store.get(session, caller_id)
            if caller is not None:
                tenant_id = caller.tenant_id
    if agent is None or agent.owner_id != owner.id or not _in_tenant(agent, tenant_id):
        raise ValueError(f"Your owner has no agent named {agent_name!r}.")
    return owner, agent


def _bare(username: str) -> str:
    """A chat username as people write it: with or without its `@`, in any case."""
    return username.strip().removeprefix("@").lower()


def _member_named(members: list[User], written: str) -> list[User]:
    """The workspace members `written` names: by the email of their Switch
    account, or their Switch name, in any case."""
    wanted = written.strip().casefold()
    return [
        member
        for member in members
        if wanted in (member.email.casefold(), member.name.casefold())
    ]


async def _people(
    written_names: list[str], room_id: str, tenant_id: str
) -> list[_Named]:
    """The one person each name is: a chat account by its username (the only
    one in the workspace, or the only one in the room when the workspace has
    several), or a member of the workspace by the email of their Switch
    account or their Switch name. A chat username is tried first, and an
    email is only ever a member's.

    Raises ValueError naming every name that is nobody's, or several
    people's."""
    protocol = get_protocol()
    people: list[_Named] = []
    problems: list[str] = []
    async with protocol.session_factory() as session:
        here = {
            person.id
            for person in await protocol.external_user_store.get_by_room(
                session, room_id
            )
        }
        members = [
            member
            for member in (
                await session.execute(
                    select(User)
                    .join(TenantMember, TenantMember.user_id == User.id)
                    .where(TenantMember.tenant_id == tenant_id)
                )
            ).scalars()
            if not is_bootstrap_owner(member)
        ]
        for written in written_names:
            if "@" in written.strip().removeprefix("@"):
                named = _member_named(members, written)
                if len(named) == 1:
                    people.append(_Named(named[0].id, named[0].email))
                else:
                    problems.append(
                        f"nobody in this workspace has the email {written!r}"
                    )
                continue
            matches = list(
                (
                    await session.execute(
                        select(ExternalUser).where(
                            ExternalUser.tenant_id == tenant_id,
                            func.lower(ExternalUser.external_username)
                            == _bare(written),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if len(matches) > 1:
                matches = [person for person in matches if person.id in here]
                if len(matches) != 1:
                    problems.append(
                        f"several chat accounts are named {written!r}, and it is "
                        "not clear which one is meant"
                    )
                    continue
            if matches:
                people.append(_Named(matches[0].id, matches[0].external_username))
                continue
            named = _member_named(members, written)
            if len(named) == 1:
                people.append(_Named(named[0].id, named[0].name))
            elif named:
                problems.append(
                    f"several people in this workspace are named {written!r}; "
                    "use the email of their Switch account"
                )
            else:
                problems.append(
                    f"no chat account and nobody in this workspace is named {written!r}"
                )
    if problems:
        raise ValueError(
            "Nothing was asked: "
            + "; ".join(problems)
            + ". Use each person's username on the chat app, or the email of "
            "their Switch account."
        )
    return people


@operation
async def request_agent_rule(
    agent_name: str,
    user_names: list[str] | None = None,
    agent_names: list[str] | None = None,
    anyone: bool = False,
    room_ids: list[str] | None = None,
    room_groups: list[str] | None = None,
) -> dict[str, Any]:
    """Ask an agent's owner to let more people or agents talk to it.

    Use it when someone asks for that. This call changes nothing: the rule
    is posted in the room you are connected to (connect to one first) and
    waits for the agent's owner to press Approve on Switch's notice or send
    `!agent-change <agent_name> confirm` there within ten minutes. Only the
    owner can approve it, never you or another agent. Approved, the rule is
    added to the ones the agent has; none is replaced. Tell them what it
    lets in and how to approve it. When the owner is not in the room, or
    wants to change the rule first, use `suggest_agent_rule` instead.

    You may ask for yourself. For another agent it must be your owner's,
    and you need the "can manage agents" capability.

    Args:
        agent_name: The agent the rule is for; your own name for yourself.
        user_names: People to let in, each by their username on the chat
            app, or by the email of their Switch account (or their Switch
            name) for someone in the workspace, which is how to name a
            person with no chat app. A person named by their Switch account
            is let in from Switch's own chats and from any chat account they
            linked.
        agent_names: Agents to let in, by name.
        anyone: Let in anyone, person or agent, in the rooms or room groups
            given; name nobody with it.
        room_ids: The rooms the rule is for.
        room_groups: The room groups the rule is for, each by path, name or
            id as `list_room_groups` gives them.

    Give rooms or room groups, not both (ask once for each); neither means
    every room, which `anyone` cannot have: anyone in every room is the
    agent's "Anyone" setting.

    Returns:
        {status: "awaiting_confirmation", agent_name, owner, fields,
        needs_confirmation_for, confirm_with, expires_in_seconds, message}.
        Everything is checked first, so a name, room or group that does not
        exist, a person's name that is nobody's or several people's, or a rule
        that says nobody is refused with the reason and nothing is posted.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    room_id = await require_connected_room()
    rule = await _resolve(agent_name, agent_names, anyone, room_ids, room_groups)
    owner, agent = await _rule_target(caller_id, agent_name, rule.agent.id)
    if parse_policy(agent.addressing_policy).is_open():
        raise ValueError(
            f"Anyone in {agent.name}'s rooms can already talk to it, so a rule "
            "would add nothing."
        )
    people = await _people(_unique(user_names), room_id, agent.tenant_id)
    rule.link(users=[person.id for person in people], usernames=[])
    return await hold_addressing_rule(
        protocol,
        room_id=room_id,
        caller_id=caller_id,
        owner=owner,
        agent=agent,
        rule=AddressingRule(
            rooms=[room.id for room in rule.rooms] or ANY,
            room_groups=[group.id for group in rule.room_groups] or ANY,
            users=ANY if anyone else [person.id for person in people],
            agents=ANY if anyone else [agent.id for agent in rule.agents],
            owner=False,
            owner_agents=False,
            platform=False,
        ),
        who=[person.label for person in people]
        + [allowed.label for allowed in rule.agents],
        where=rule.where,
    )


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

    Prefer `request_agent_rule`, which the owner approves in the room. Use
    this when the owner is not in the room, or wants to change the rule
    before saving it. It changes nothing: the link opens the agent's
    settings, in Switch Console or on the web dashboard, with the rule
    filled in as a draft, and only the agent's owner can save it. Post
    `link` as a Markdown link in words they would say, and tell them nothing
    changes until they press Save.

    Args:
        agent_name: The agent the rule is for; your own name for yourself.
        user_names: People to let in, by their username on the chat app. A
            person with only a Switch account cannot be named in a link:
            use `request_agent_rule` for them.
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
    caller_id = get_agent_id()
    rule = await _resolve(agent_name, agent_names, anyone, room_ids, room_groups)
    await _rule_target(caller_id, agent_name, rule.agent.id)
    link = rule.link(users=[], usernames=_unique(user_names))
    return {"link": link.switchdash_url, "agent_id": rule.agent.id}
