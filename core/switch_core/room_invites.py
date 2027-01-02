"""Who may invite an agent into a room: one rule for every way in.

An agent can be brought into a room four ways: the Gateway's room routes
(Switch Console and the web UI), an agent's `invite_agent_to_room` and
`create_room` tools, `!invite-agent` posted in the room, and a room made from
a template or YAML document, by a person or an agent (`rooms_yaml`). All of
them ask this module, so they agree.

The rule: the inviter must be **in the room**, and **allowed to address** the
agent being invited. An agent sitting in a room sees everything said there, so
pulling in an agent you could not talk to yourself would hand someone else's
restricted agent a view of a room its owner never chose.

- *In the room* is `RoomStore.involved_room_ids`: the inviter owns the room,
  is in it (in Switch Console or through a platform account they claimed), or
  owns an agent in it. The operator always counts; a workspace admin is in the
  rooms they take part in, as anyone is.
- *Allowed to address* is the target's own addressing policy, read exactly as
  it would be for a message from the inviter.
- An agent inviting through its tool is judged as its owner. It also passes
  when the target's policy admits that agent itself: the target's owner chose
  to trust it by name, which is no wider than letting it send the request.
- Someone posting `!invite-agent` is in the channel, so counts as in the room
  whether or not their chat account is linked to a Switch user; the policy
  then decides, which for an unlinked poster means only open agents.
- An agent's own account added to a channel on a platform that doesn't say
  by whom (`unnamed_inviter_may_invite`) is judged as an unlinked poster:
  only an agent anyone may address there comes in.

Each refusal says why in plain words, the same on every path.

Direct and group conversations are not this module's concern: who is in them
is changed only from inside (`require_membership_changeable_from_outside`),
which the outside paths check before this one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from switch_core.addressing import allows_on_behalf_of, can_address, parse_policy
from switch_core.agent_display_name import agent_label_with_identifier
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.delivery.addressing import ADDRESSING_UNCLAIMED_MESSAGE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.db.models import Agent, Room
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.external_user_store import ExternalUserStore
    from switch_core.db.stores.room_store import RoomStore
    from switch_core.delivery.addressing import AddressingResolver


NOT_IN_ROOM_REFUSAL = (
    "You can't invite agents to this room because you're not in it. Only "
    "people in the room, and workspace admins, can bring agents in."
)


def not_addressable_refusal(target: Agent, *, markdown: bool = False) -> str:
    """The refusal for an agent the inviter may not address.

    Plain text by default, for the Gateway and the agent tools, which show it
    as it is. `markdown` writes the agent the way chat notices do, its
    identifier in a code span. Neither form has a leading `@`: it may be
    posted to a room, where a live mention would address the agent.
    """
    if markdown:
        label = agent_label_with_identifier(target.display_name, target.name)
    elif target.display_name:
        label = f"{target.display_name} ({target.name})"
    else:
        label = target.name
    return (
        f"You can't invite {label}: it doesn't take requests from you, so you "
        "can't bring it into a room either. Ask its owner to invite it, or to "
        "let you address it."
    )


async def chat_invite_refusal(
    resolver: AddressingResolver,
    session: AsyncSession,
    *,
    target: Agent,
    room_id: str,
    sender: str,
    markdown: bool,
) -> str | None:
    """Why the person posting in a bridged room as `sender` may not invite
    `target`, or None when they may: the rule for `!invite-agent` and for a
    notice's Invite button alike.

    Whoever posts in the channel is in the room, linked chat account or not,
    so what is left is whether they may address the agent. An unlinked poster
    passes only an agent anyone may address, and is told how to link when
    linking is what stands in the way. `markdown` as for
    `not_addressable_refusal`.
    """
    decision = await resolver.permitted(
        session, agent=target, room_id=room_id, sender=sender
    )
    if decision.allowed:
        return None
    refusal = not_addressable_refusal(target, markdown=markdown)
    if decision.refusal == ADDRESSING_UNCLAIMED_MESSAGE:
        refusal += (
            " If it's yours, this chat account isn't linked to your "
            "Switch user yet: link it in Switch Console and try again."
        )
    return refusal


async def unnamed_inviter_may_invite(
    resolver: AddressingResolver,
    session: AsyncSession,
    *,
    target: Agent,
    room_id: str,
) -> bool:
    """Whether someone Switch cannot name may bring `target` into the room:
    an agent anyone may address there, as a chat account nobody linked is
    judged (`chat_invite_refusal`)."""
    return parse_policy(target.addressing_policy).allows(
        room_id=room_id,
        group_id=await resolver.group_of(session, room_id),
        sender_kind="user",
        sender_id="",
        sender_user_ids=[],
        sender_owner_user_id=None,
        owner_user_id=target.owner_id,
    )


class InviteRefused(PermissionError):
    """An invite the rule does not allow. `str()` is the refusal to show."""


async def _takes_part(
    session: AsyncSession, room_store: RoomStore, room_id: str, user_id: str | None
) -> bool:
    if user_id is None:
        return False
    return bool(await room_store.involved_room_ids(session, user_id, [room_id]))


async def _claimed(
    session: AsyncSession, external_user_store: ExternalUserStore, user_id: str
) -> list[str]:
    """The platform accounts a Switch user has claimed."""
    return [ext.id for ext in await external_user_store.get_by_user(session, user_id)]


def _admits_user(
    target: Agent,
    *,
    room_id: str,
    group_id: str | None,
    user_id: str,
    claimed: list[str],
) -> bool:
    """Whether the target's policy admits a Switch user speaking themselves,
    any platform account they claimed included. `room_id` is "" for a room not
    made yet, where a rule naming particular rooms admits nobody."""
    return allows_on_behalf_of(
        parse_policy(target.addressing_policy),
        room_id=room_id,
        group_id=group_id,
        user_id=user_id,
        external_user_ids=claimed,
        owner_user_id=target.owner_id,
    )


async def _user_may_address(
    session: AsyncSession,
    external_user_store: ExternalUserStore,
    target: Agent,
    *,
    room: Room,
    user_id: str,
) -> bool:
    """Whether a Switch user may address `target` in `room` themselves."""
    if parse_policy(target.addressing_policy).is_open():
        return True
    return _admits_user(
        target,
        room_id=room.id,
        group_id=room.group_id,
        user_id=user_id,
        claimed=await _claimed(session, external_user_store, user_id),
    )


def _admits_agent(
    target: Agent,
    *,
    room_id: str,
    group_id: str | None,
    caller: Agent,
    caller_owner_id: str | None,
) -> bool:
    """Whether the policy admits `caller` itself: by name, or through an
    owner's-agents rule when both share an owner."""
    return can_address(
        parse_policy(target.addressing_policy),
        room_id=room_id,
        group_id=group_id,
        sender_kind="agent",
        sender_id=caller.id,
        sender_user_ids=[],
        sender_owner_user_id=caller_owner_id,
        owner_user_id=target.owner_id,
    )


async def _agent_or_owner_may_address(
    session: AsyncSession,
    external_user_store: ExternalUserStore,
    target: Agent,
    *,
    room_id: str,
    group_id: str | None,
    caller: Agent,
) -> bool:
    """Whether an agent acting for its owner may address `target`: the owner
    may, or the target trusts that agent itself."""
    if parse_policy(target.addressing_policy).is_open():
        return True
    owner_id = await acting_owner_id(session, caller)
    if _admits_agent(
        target,
        room_id=room_id,
        group_id=group_id,
        caller=caller,
        caller_owner_id=owner_id,
    ):
        return True
    return owner_id is not None and _admits_user(
        target,
        room_id=room_id,
        group_id=group_id,
        user_id=owner_id,
        claimed=await _claimed(session, external_user_store, owner_id),
    )


async def require_user_may_invite(
    session: AsyncSession,
    room_store: RoomStore,
    external_user_store: ExternalUserStore,
    *,
    room: Room,
    targets: list[Agent],
    user_id: str,
    is_operator: bool,
) -> None:
    """Raise `InviteRefused` unless the Switch user may invite every one of
    `targets` into `room`. The operator counts as in every room; a workspace
    admin is in the rooms they take part in, as anyone is."""
    if not is_operator and not await _takes_part(session, room_store, room.id, user_id):
        raise InviteRefused(NOT_IN_ROOM_REFUSAL)
    for target in targets:
        if not await _user_may_address(
            session, external_user_store, target, room=room, user_id=user_id
        ):
            raise InviteRefused(not_addressable_refusal(target))


async def require_agent_may_invite(
    session: AsyncSession,
    room_store: RoomStore,
    external_user_store: ExternalUserStore,
    *,
    room: Room,
    targets: list[Agent],
    caller: Agent,
    owner_is_operator: bool,
) -> None:
    """Raise `InviteRefused` unless `caller` may invite every one of
    `targets` into `room`.

    Judged as the caller's owner. An agent already in the room counts as in
    it too: its owner then owns an agent there anyway, and an agent nobody
    owns keeps the reach it has always had in rooms it belongs to.
    """
    in_room = (
        owner_is_operator
        or caller.id in await room_store.get_agent_ids(session, room.id)
        or await _takes_part(
            session, room_store, room.id, await acting_owner_id(session, caller)
        )
    )
    if not in_room:
        raise InviteRefused(NOT_IN_ROOM_REFUSAL)
    for target in targets:
        if not await _agent_or_owner_may_address(
            session,
            external_user_store,
            target,
            room_id=room.id,
            group_id=room.group_id,
            caller=caller,
        ):
            raise InviteRefused(not_addressable_refusal(target))


async def require_agent_may_add_to_new_room(
    session: AsyncSession,
    external_user_store: ExternalUserStore,
    *,
    targets: list[Agent],
    caller: Agent,
    group_id: str | None,
) -> None:
    """Raise `InviteRefused` unless `caller` may put every one of `targets`
    into a room it is creating. Its owner owns the new room, so is in it;
    what is left is the address check, judged as for an invite."""
    for target in targets:
        if not await _agent_or_owner_may_address(
            session,
            external_user_store,
            target,
            room_id="",
            group_id=group_id,
            caller=caller,
        ):
            raise InviteRefused(not_addressable_refusal(target))


async def require_user_may_add_to_new_room(
    session: AsyncSession,
    external_user_store: ExternalUserStore,
    *,
    targets: list[Agent],
    user_id: str,
    group_id: str | None,
) -> None:
    """Raise `InviteRefused` unless the Switch user may put every one of
    `targets` into a room they are creating. The creator owns the room, so
    is in it; what is left is whether they may address each agent."""
    claimed: list[str] | None = None
    for target in targets:
        if parse_policy(target.addressing_policy).is_open():
            continue
        if claimed is None:
            claimed = await _claimed(session, external_user_store, user_id)
        if not _admits_user(
            target, room_id="", group_id=group_id, user_id=user_id, claimed=claimed
        ):
            raise InviteRefused(not_addressable_refusal(target))


async def invitable_agent_ids(
    session: AsyncSession,
    room_store: RoomStore,
    external_user_store: ExternalUserStore,
    *,
    agents: list[Agent],
    user_id: str,
    is_operator: bool,
    room: Room | None,
) -> list[str]:
    """Of `agents`, the ids the Switch user may invite: into `room`, less the
    agents already in it, or into a new room when `room` is None. Nothing at
    all when they are not in `room`. What a picker should offer, so it never
    lists an agent the invite would refuse."""
    present: set[str] = set()
    if room is not None:
        if not is_operator and not await _takes_part(
            session, room_store, room.id, user_id
        ):
            return []
        present = set(await room_store.get_agent_ids(session, room.id))
    claimed = await _claimed(session, external_user_store, user_id)
    return [
        agent.id
        for agent in agents
        if agent.id not in present
        and (
            parse_policy(agent.addressing_policy).is_open()
            or _admits_user(
                agent,
                room_id=room.id if room is not None else "",
                group_id=room.group_id if room is not None else None,
                user_id=user_id,
                claimed=claimed,
            )
        )
    ]


async def with_subagents(
    session: AsyncSession,
    agent_store: AgentStore,
    agents: list[Agent],
    include_subagents_for: list[str] | None,
) -> list[Agent]:
    """`agents` plus the subagents of those named in `include_subagents_for`
    (ids or names), which come into the room with their parent and so are
    judged by the same rule: each has its own addressing policy."""
    if not include_subagents_for:
        return agents
    wanted = set(include_subagents_for)
    parents = [a.id for a in agents if a.id in wanted or a.name in wanted]
    known = {a.id for a in agents}
    children = await agent_store.get_children(session, parents)
    return agents + [child for child in children if child.id not in known]
