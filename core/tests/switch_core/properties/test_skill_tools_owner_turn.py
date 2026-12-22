"""Checks `skills.owner-turn-only`: an agent changes its owner's skills, or
lists them, only when its owner asked.

A table, not a search. Each row is a situation a call is made in and each
column is a call to one of the skill tools. A cell is either let through, and
then what it did is checked, or refused, and then the sentence the agent is
given is checked in full and so is that nothing was written. What a row
refuses is written in the row, not worked out from the code under test.

Some columns reach for someone else's skills. Where a row lets those calls
through, the cell shows what sharing lets a call reach, which is more than
the statement says; the catalog's notes say why they are here.

The tools are taken from the operation registry by name and called as the
front doors call them, with the caller in the call context. A refusal is an
exception, and both doors send its text to the agent as it is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_and_owner_agents_policy, owner_only_policy
from switch_core.bridges.agent.operations import skills as skills_module
from switch_core.bridges.agent.operations.agent_management import (
    disable_agent_management,
    enable_agent_management,
)
from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    CallerSession,
    call_context,
)
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.registry import (
    all_operations,
    declared_operations,
    disable_operation_group,
    enable_operation_group,
)
from switch_core.bridges.agent.operations.skills import SKILL_LIBRARY_OPERATIONS
from switch_core.bridges.agent.registration_bootstrap import ensure_bootstrap_owner
from switch_core.db.models import (
    Agent,
    AuditEvent,
    Room,
    Skill,
    SkillBlob,
    SkillFile,
    Tenant,
    User,
    agent_user_skills,
    require_tenant_id,
    room_user_skills,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.room_policy import RoomPermissionError
from switch_core.skills_service import set_skills_change_notifier
from switch_core.tenant_context import tenant_scope
from tests.switch_core.bridges.agent.skill_tools_harness import (
    FakeProtocol,
    RecordingNotifier,
    add_member_client,
    add_message_sent_into_turn,
    add_platform_client,
    add_room_message,
    add_turn_under_way,
    caller_session,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

# ── What is there before a call ──────────────────────────────────────────────
# `helper` is the agent that calls. alice owns it, and `peer` too, which only
# she can address, and `elsewhere`, which is in another workspace. bob owns
# `bobs-bot`. alice's skills, and which of her agents wears each:
_WORN_BY = {
    "kept": "helper",
    "mine": "helper",
    "worn": "helper",
    "loose": None,
    "peer-kept": "peer",
    "peer-worn": "peer",
    "on-room": None,
    "to-share": None,
    "to-unshare": None,
    "bobs-worn": "bobs-bot",
}
_ALICES_SHARED = frozenset({"to-unshare", "bobs-worn"})
# bob's skills, each under the id a call names it by: its name, whether it is
# shared, and whether it is in the calling agent's workspace. The two he
# shares differ only in the workspace they are in. No agent wears any of them.
_SHARED_HERE = "skill-bob-shares-here"
_KEPT_TO_HIMSELF = "skill-bob-keeps"
_SHARED_ELSEWHERE = "skill-bob-shares-elsewhere"
_NOBODY_HAS = "skill-nobody-has"
_BOBS = {
    _SHARED_HERE: ("bobs-shared", True, True),
    _KEPT_TO_HIMSELF: ("bobs-own", False, True),
    _SHARED_ELSEWHERE: ("far-shared", True, False),
}
_BOBS_NAMES = {name for name, _shared, _here in _BOBS.values()}
# alice's room, which `on-room` of hers is on, and `loose` can go on.
_ALICES_ROOM = "room-alice-owns"
# Every table a skill tool writes to. An agent's revision is not among them:
# the tools raise it only through the notifier, which `_held` keeps as well.
_WRITTEN_TO = (
    Skill.__table__,
    SkillFile.__table__,
    SkillBlob.__table__,
    agent_user_skills,
    room_user_skills,
    AuditEvent.__table__,
)


@dataclass(frozen=True)
class _Held:
    """What the skill tools can change: the rows of the tables they write to,
    and which agents were told their skills changed."""

    rows: dict[str, list[tuple[Any, ...]]]
    told: list[list[str]]
    # The same, as the checks below ask of it.
    worn: frozenset[tuple[str, str]]
    texts: dict[str, str]
    on_room: frozenset[str]
    shared: frozenset[str]


async def _held(
    session_factory: async_sessionmaker[AsyncSession], notifier: RecordingNotifier
) -> _Held:
    async with session_factory() as session:
        rows = {
            table.name: sorted(
                (tuple(row) for row in await session.execute(select(table))), key=repr
            )
            for table in _WRITTEN_TO
        }
        worn = await session.execute(
            select(Agent.name, Skill.slug)
            .join(agent_user_skills, agent_user_skills.c.agent_id == Agent.id)
            .join(Skill, Skill.id == agent_user_skills.c.skill_id)
        )
        on_room = await session.execute(
            select(Skill.slug)
            .join(room_user_skills, room_user_skills.c.skill_id == Skill.id)
            .where(room_user_skills.c.room_id == _ALICES_ROOM)
        )
        texts = await session.execute(
            select(Skill.slug, SkillFile.content_sha256)
            .join(SkillFile, SkillFile.skill_id == Skill.id)
            .where(SkillFile.path == "SKILL.md")
        )
        shared = await session.scalars(
            select(Skill.slug).where(Skill.read_visibility == "public")
        )
        return _Held(
            rows=rows,
            told=[list(agents) for agents in notifier.changed],
            worn=frozenset((agent, skill) for agent, skill in worn),
            texts={skill: text for skill, text in texts},
            on_room=frozenset(on_room.scalars()),
            shared=frozenset(shared),
        )


# ── The calls ────────────────────────────────────────────────────────────────

# What a call that was let through has to show: its answer, and what was held
# before and after it.
Shown = Callable[[dict[str, Any], _Held, _Held], bool]


def _lists_the_library(answer: dict[str, Any], was: _Held, now: _Held) -> bool:
    """The owner's skills and nobody else's."""
    listed = [skill["name"] for skill in answer["library"]]
    return sorted(listed) == sorted(set(was.texts) - _BOBS_NAMES) and now == was


def _lists_what_is_shared(answer: dict[str, Any], was: _Held, now: _Held) -> bool:
    """The one skill someone else shares in this workspace: not the one they
    keep to themselves, and not the one shared in the other workspace."""
    listed = [(skill["id"], skill["name"]) for skill in answer["shared"]]
    return listed == [(_SHARED_HERE, "bobs-shared")] and now == was


def _lists_only_what_is_shared(answer: dict[str, Any], was: _Held, now: _Held) -> bool:
    return "library" not in answer and _lists_what_is_shared(answer, was, now)


def _lists_both(answer: dict[str, Any], was: _Held, now: _Held) -> bool:
    return _lists_the_library(answer, was, now) and _lists_what_is_shared(
        answer, was, now
    )


def _reads(skill: str) -> Shown:
    return lambda answer, was, now: f"# {skill}\n" in answer["content"] and now == was


def _saves_new(skill: str) -> Shown:
    return lambda answer, was, now: (
        answer["created"] is True and skill not in was.texts and skill in now.texts
    )


def _edits(skill: str) -> Shown:
    return lambda answer, was, now: (
        answer["created"] is False and was.texts[skill] != now.texts[skill]
    )


def _puts_on(agent: str, skill: str) -> Shown:
    return lambda answer, was, now: now.worn - was.worn == {(agent, skill)}


def _takes_off(agent: str, skill: str) -> Shown:
    return lambda answer, was, now: was.worn - now.worn == {(agent, skill)}


def _puts_on_room(skill: str) -> Shown:
    return lambda answer, was, now: now.on_room - was.on_room == {skill}


def _takes_off_room(skill: str) -> Shown:
    return lambda answer, was, now: was.on_room - now.on_room == {skill}


def _shares(skill: str) -> Shown:
    return lambda answer, was, now: (
        answer["shared"] is True and skill not in was.shared and skill in now.shared
    )


def _unshares(skill: str) -> Shown:
    return lambda answer, was, now: (
        answer["shared"] is False and skill in was.shared and skill not in now.shared
    )


# What a call is told when what it names is not there for it to act on.
_NOT_WORN = "Skill {!r} is not attached to this agent"
_NOT_THE_OWNERS_AGENT = "Managed agent {!r} not found for your owner."
_NO_SUCH_ID = "Skill {!r} not found."


@dataclass(frozen=True)
class _Call:
    operation: str
    arguments: dict[str, str]
    # The word a refusal uses for what the tool does. None for a tool that is
    # not held to the owner's turn.
    verb: str | None
    shows: Shown | None = None
    # Whether it reaches past the calling agent: it names another agent, or
    # edits a skill another agent wears. That takes leave to manage agents.
    reaches_another: bool = False
    # What it is told when nothing else refuses it and what it names is not
    # there for it: a skill the agent does not wear, an agent not its owner's.
    finds_nothing: str | None = None
    # Whether it changes a room's settings on the owner's behalf, which an
    # agent that takes requests from anyone else may not do with its owner's
    # rights (the room rule's `owner_rights`).
    configures_room: bool = False
    # For `read_skill` on an unattached Library skill: on a non-owner turn it
    # answers "not attached" rather than leaking whether the skill exists.
    hidden_if_refused: str | None = None

    def __str__(self) -> str:
        arguments = ", ".join(
            f"{key}={value!r}" for key, value in self.arguments.items()
        )
        return f"{self.operation}({arguments})"


def _on_another(operation: str, skill: str, agent: str, shows: Shown | None) -> _Call:
    """`operation` naming another agent: done when `shows` says what it does,
    and otherwise told the agent is not the owner's."""
    return _Call(
        operation,
        {"name": skill, "agent_name": agent},
        operation.removesuffix("_skill"),
        shows,
        reaches_another=True,
        finds_nothing=None if shows else _NOT_THE_OWNERS_AGENT.format(agent),
    )


# In the order they are made. Each acts on a skill of its own, so that one
# call going through does not change what the next one finds.
_CALLS = (
    _Call("list_skills", {}, "list", _lists_the_library),
    # `read_skill` on a skill the agent wears is not gated by the owner's turn
    # (the agent is sent it anyway). Reading an unattached skill in the owner's
    # Library (`loose`, `peer-kept`) succeeds only on the owner's turn and
    # answers "not attached" on any other turn so it neither reads nor leaks it.
    _Call("read_skill", {"name": "kept"}, None, _reads("kept")),
    _Call(
        "read_skill",
        {"name": "loose"},
        "read",
        _reads("loose"),
        hidden_if_refused=_NOT_WORN.format("loose"),
    ),
    _Call(
        "read_skill",
        {"name": "peer-kept"},
        "read",
        _reads("peer-kept"),
        hidden_if_refused=_NOT_WORN.format("peer-kept"),
    ),
    _Call(
        "save_skill",
        {"name": "fresh", "content": "# Fresh\n"},
        "save",
        _saves_new("fresh"),
    ),
    _Call(
        "save_skill", {"name": "mine", "content": "# Edited\n"}, "save", _edits("mine")
    ),
    _Call("attach_skill", {"name": "loose"}, "attach", _puts_on("helper", "loose")),
    _Call("detach_skill", {"name": "worn"}, "detach", _takes_off("helper", "worn")),
    # A room's skills, in a room alice owns: changing them is held to her
    # turn like every other change, and reaches no other agent of hers.
    _Call(
        "attach_skill_to_room",
        {"name": "loose", "room_id": _ALICES_ROOM},
        "change",
        _puts_on_room("loose"),
        configures_room=True,
    ),
    # Taking her own skill off needs only that she is in the room, which any
    # agent of hers may do for her.
    _Call(
        "detach_skill_from_room",
        {"name": "on-room", "room_id": _ALICES_ROOM},
        "change",
        _takes_off_room("on-room"),
    ),
    _Call(
        "save_skill",
        {"name": "peer-kept", "content": "# Edited\n"},
        "save",
        _edits("peer-kept"),
    ),
    # A shared skill worn by another member's agent: editing it needs only the
    # owner's turn, never "can manage agents".
    _Call(
        "save_skill",
        {"name": "bobs-worn", "content": "# Edited for bob\n"},
        "save",
        _edits("bobs-worn"),
    ),
    _Call("share_skill", {"name": "to-share"}, "share", _shares("to-share")),
    _Call("unshare_skill", {"name": "to-unshare"}, "unshare", _unshares("to-unshare")),
    _on_another("attach_skill", "loose", "peer", _puts_on("peer", "loose")),
    _on_another("detach_skill", "peer-worn", "peer", _takes_off("peer", "peer-worn")),
    _on_another("attach_skill", "loose", "bobs-bot", None),
    _on_another("detach_skill", "loose", "bobs-bot", None),
    _on_another("attach_skill", "loose", "elsewhere", None),
    _on_another("detach_skill", "loose", "elsewhere", None),
    # What other people share is listed only for the owner as well, and so is
    # attaching a skill by its id, which is how a shared one is attached.
    _Call("list_skills", {"scope": "shared"}, "list", _lists_only_what_is_shared),
    _Call("list_skills", {"scope": "all"}, "list", _lists_both),
    _Call(
        "attach_skill",
        {"skill_id": _SHARED_HERE},
        "attach",
        _puts_on("helper", "bobs-shared"),
    ),
    # An id the owner may not use is answered as an id nobody has: a skill
    # someone keeps to themselves, and one shared in another workspace.
    *(
        _Call(
            "attach_skill",
            {"skill_id": skill_id},
            "attach",
            finds_nothing=_NO_SUCH_ID.format(skill_id),
        )
        for skill_id in (_KEPT_TO_HIMSELF, _SHARED_ELSEWHERE, _NOBODY_HAS)
    ),
)


@pytest.mark.property("skills.owner-turn-only")
def test_every_skill_tool_is_in_the_table() -> None:
    """A new skill tool has to be given a column, and with it a decision on
    whether the owner's turn gates it. The tools are those of the skills
    group, which exist only while the skills feature is on, and any other
    tool declared in the skills module or with `skill` in its name."""
    # The registry is the whole process's, and a test before this one may have
    # left the group on (building the agent app with the feature on does), so
    # the group is switched off to see what it adds, and left as it was found.
    found = set(all_operations())
    disable_operation_group(SKILL_LIBRARY_OPERATIONS)
    without = set(all_operations())
    enable_operation_group(SKILL_LIBRARY_OPERATIONS)
    try:
        in_the_group = set(all_operations()) - without
    finally:
        if found == without:
            disable_operation_group(SKILL_LIBRARY_OPERATIONS)
    assert in_the_group >= {
        "list_skills",
        "save_skill",
        "attach_skill",
        "detach_skill",
        "share_skill",
        "unshare_skill",
    }
    tools = in_the_group | {
        name
        for name, tool in declared_operations().items()
        if "skill" in name or tool.fn.__module__ == skills_module.__name__
    }
    assert tools == {call.operation for call in _CALLS}
    assert {call.operation for call in _CALLS if call.verb is None} == {"read_skill"}


# ── The refusals, as the agent is given them ─────────────────────────────────

_NOT_ONLY_THE_OWNERS = (
    "Only alice, who owns helper, can have it {action} skills, and this request "
    "isn't only theirs: someone else's message is part of it. The agent's owner "
    "has to ask."
)
_CANNOT_TELL = (
    "Agent helper takes requests from people other than its owner, and Switch "
    "couldn't confirm this request is its owner's, so it cannot {action} skills. "
    "The agent's owner has to ask in a new message, or make the agent answer "
    "only them."
)
_CANNOT_TELL_YET = (
    "Agent helper takes requests from people other than its owner, and a turn in "
    "progress has been running for over 30 minutes so Switch couldn't confirm "
    "this request is its owner's; it cannot {action} skills. The agent's owner "
    "can try again when the current turn ends, or make the agent answer only "
    "them."
)
_AN_OPEN_DOOR = (
    "Agent helper takes requests from its owner's other agents, and one of them, "
    "open-door, takes requests from other people, so it cannot {action} skills "
    "when the requester can't be confirmed. The agent's owner has to ask "
    "directly, or make open-door answer only its owner (or its owner and their "
    "agents)."
)
_AN_OPEN_DOOR_YET = (
    "Agent helper takes requests from its owner's other agents, and one of them, "
    "open-door, takes requests from other people, and a turn in progress has "
    "been running for over 30 minutes so Switch couldn't confirm the requester; "
    "it cannot {action} skills. The agent's owner can try again when the current "
    "turn ends, or make open-door answer only its owner (or its owner and their "
    "agents)."
)
_NO_OWNER = "Agent helper has no owner, so it cannot {action} skills."
_NOT_WITH_OWNER_RIGHTS = (
    "This agent takes requests from people other than its owner, so it can't "
    "use its owner's rights to change this room. Ask the room's owner, or "
    "change it yourself."
)
_MAY_NOT_MANAGE = (
    "Agent helper is not allowed to manage agents. Ask your owner to enable 'can "
    "manage agents' for helper on its agent page in the Switch gateway."
)
_NOT_ON_FOR_THE_WORKSPACE = (
    "Agent management isn't turned on for this workspace on this server."
)
_NOT_ON_FOR_THE_SERVER = (
    "Agent management is not turned on on this Switch server, so this agent "
    "cannot manage skills on another agent."
)


# ── The situations ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Situation:
    name: str
    # What the call is made from; `_seed_turns` says what each one puts in
    # place.
    turn: str = "no session"
    # Who may address the calling agent.
    answers: str = "anyone"
    # Whether alice has another agent, `open-door`, that anyone may address.
    open_door: bool = False
    # Whether anyone may address `elsewhere`, alice's agent in the other
    # workspace. Otherwise only she can.
    open_elsewhere: bool = False
    # Leave to manage agents: "yes", or which of its three parts is missing.
    manages: str = "yes"
    owned: bool = True
    # What the row refuses. `refused` is given to every call the owner's turn
    # gates, and `refused_reach` to those that reach past the calling agent.
    refused: str | None = None
    refused_reach: str | None = None

    def __str__(self) -> str:
        return self.name


# When Switch cannot tell who asked, it rests on who could have: nobody but
# the owner; anybody; or one of the owner's agents, which this one answers,
# where anybody can address that one.
_WHO_COULD_HAVE_ASKED: tuple[tuple[str, dict[str, Any]], ...] = (
    ("only the owner can address it", {"answers": "its owner"}),
    ("anyone can address it", {"refused": _CANNOT_TELL}),
    (
        "one of the owner's agents answers anyone",
        {
            "answers": "its owner and their agents",
            "open_door": True,
            "refused": _AN_OPEN_DOOR,
        },
    ),
)

_SITUATIONS = (
    # Who asked is known. A second session of the same agent is answering
    # the other person, to show it is this session's turn that counts.
    _Situation("the owner's turn", turn="the owner's"),
    _Situation(
        "someone else's turn", turn="someone else's", refused=_NOT_ONLY_THE_OWNERS
    ),
    _Situation(
        "the owner's turn, with someone else's message sent into it",
        turn="the owner's, joined by someone else",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    _Situation(
        "the owner's turn, with someone else's queued behind it",
        turn="the owner's, someone else's queued",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # An agent's message is not the owner's, whoever owns that agent.
    _Situation(
        "a turn the owner's other agent's message started",
        turn="the owner's agent's",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    _Situation(
        "a turn someone else's agent's message started",
        turn="someone else's agent's",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # A message Switch itself posts is whose it says it is for.
    _Situation("a turn Switch started for the owner", turn="Switch's, for the owner"),
    _Situation(
        "a turn Switch started for someone else",
        turn="Switch's, for someone else",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    _Situation(
        "a turn Switch started for nobody",
        turn="Switch's, for nobody",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # What Switch posts for an agent is that agent speaking, not its owner.
    _Situation(
        "a turn Switch started for the owner's other agent",
        turn="Switch's, for the owner's agent",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # Only Switch's own account can say whom a message is for: the same mark
    # on a person's message changes nothing.
    _Situation(
        "a turn someone else's message started, marked as Switch's for the owner",
        turn="someone else's, marked for the owner",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    _Situation(
        "a turn started by a message from an account Switch does not know",
        turn="a stranger's",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # A controller keeps its sessions to itself, so every turn of the agent's
    # in the room counts, whichever session it is in.
    _Situation(
        "someone else's turn in another session of the room, under a controller",
        turn="someone else's beside the owner's, one room under a controller",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # Who asked is not known, each way that happens.
    *(
        _Situation(f"{unknown}, {who}", turn=turn, **how)
        for unknown, turn in (
            ("no session named", "no session"),
            ("a session with no turn under way", "a session with no turn"),
            ("a turn no message started", "no message"),
            ("a turn whose message Switch does not hold", "a missing message"),
        )
        for who, how in _WHO_COULD_HAVE_ASKED
    ),
    _Situation(
        "no session named, the owner and their agents can address it",
        answers="its owner and their agents",
    ),
    # An agent in another workspace cannot reach this one, so who can address
    # it has no bearing here.
    _Situation(
        "no session named, the owner's agent in another workspace answers anyone",
        answers="its owner and their agents",
        open_elsewhere=True,
    ),
    _Situation(
        "a controller's session that names no room, anyone can address it",
        turn="under a controller, no room",
        refused=_CANNOT_TELL,
    ),
    # A turn left unchanged for over half an hour is not dropped: the owner's
    # newer turn beside it does not make the call the owner's.
    _Situation(
        "a stale turn of someone else's and the owner's queued, one session",
        turn="stale, one session",
        refused=_CANNOT_TELL_YET,
    ),
    _Situation(
        "a stale turn of someone else's and the owner's queued, one room under a controller",
        turn="stale, one room under a controller",
        refused=_CANNOT_TELL_YET,
    ),
    _Situation(
        "a stale turn, one of the owner's agents answers anyone",
        turn="stale, one session",
        answers="its owner and their agents",
        open_door=True,
        refused=_AN_OPEN_DOOR_YET,
    ),
    _Situation(
        "a stale turn, only the owner can address it",
        turn="stale, one session",
        answers="its owner",
    ),
    # Leave to manage agents is asked only of a call that reaches past the
    # calling agent, and only once the turn is the owner's.
    _Situation(
        "the agent may not manage agents",
        turn="the owner's",
        manages="the agent may not",
        refused_reach=_MAY_NOT_MANAGE,
    ),
    _Situation(
        "agent management is not on for the workspace",
        turn="the owner's",
        manages="not on for the workspace",
        refused_reach=_NOT_ON_FOR_THE_WORKSPACE,
    ),
    _Situation(
        "agent management is not on for the server",
        turn="the owner's",
        manages="not on for the server",
        refused_reach=_NOT_ON_FOR_THE_SERVER,
    ),
    _Situation(
        "someone else's turn, and the agent may not manage agents",
        turn="someone else's",
        manages="the agent may not",
        refused=_NOT_ONLY_THE_OWNERS,
    ),
    # An agent registered on the shared token is nobody's, though the skills
    # are held under the account that stands in for an owner there and the
    # agent may manage agents.
    _Situation("the agent has no owner", owned=False, refused=_NO_OWNER),
)


def _refusal(situation: _Situation, call: _Call) -> tuple[type[Exception], str] | None:
    """What `call` is refused with in `situation`, or None when it goes
    through: the turn first, then leave to manage agents, then whether what
    it names is there."""
    if call.verb is not None:
        if situation.refused is not None:
            if call.hidden_if_refused is not None:
                return ValueError, call.hidden_if_refused
            return PermissionError, situation.refused.format(action=call.verb)
        if call.reaches_another and situation.refused_reach is not None:
            return PermissionError, situation.refused_reach
        if call.configures_room and situation.answers == "anyone":
            return RoomPermissionError, _NOT_WITH_OWNER_RIGHTS
    if call.finds_nothing is not None:
        return ValueError, call.finds_nothing
    return None


# ── Putting a situation in place ─────────────────────────────────────────────

_POLICIES: dict[str, Callable[[], dict[str, Any] | None]] = {
    "its owner": lambda: owner_only_policy([]).model_dump(),
    "its owner and their agents": lambda: owner_and_owner_agents_policy().model_dump(),
    "anyone": lambda: None,
}


async def _seed(
    session_factory: async_sessionmaker[AsyncSession], situation: _Situation
) -> CallContext:
    """Put the people, agents, skills and turns in place, and return the
    context `helper` calls from."""
    async with session_factory() as session:
        context, alice_id, bob_id, other_workspace = await _seed_here(
            session, situation
        )
        await session.commit()
    # A session works in the workspace it was opened in, so what is in the
    # other one is added from a session of its own.
    with tenant_scope(other_workspace):
        async with session_factory() as session:
            elsewhere = await add_agent(session, name="elsewhere", owner_id=alice_id)
            if not situation.open_elsewhere:
                elsewhere.addressing_policy = owner_only_policy([]).model_dump()
            await _add_bobs_skills(session, bob_id, here=False)
            await session.commit()
    return context


async def _add_skill(session: AsyncSession, skill: Skill) -> None:
    content = f"---\nname: {skill.slug}\ndescription: A skill.\n---\n# {skill.slug}\n"
    await SkillStore().create_with_files(session, skill, content=content, files={})


async def _add_bobs_skills(session: AsyncSession, bob_id: str, *, here: bool) -> None:
    """bob's skills in the workspace `session` works in: the calling agent's
    (`here`) or the other one."""
    for skill_id, (name, shared, is_here) in _BOBS.items():
        if is_here == here:
            await _add_skill(
                session,
                Skill(
                    id=skill_id,
                    tenant_id=require_tenant_id(),
                    slug=name,
                    title=name,
                    description="A skill.",
                    owner_id=bob_id,
                    read_visibility="public" if shared else "private",
                ),
            )


async def _seed_here(
    session: AsyncSession, situation: _Situation
) -> tuple[CallContext, str, str, str]:
    """Everything in the calling agent's workspace. Returns the context it
    calls from, its owner's id, bob's, and the id of the other workspace."""
    if situation.owned:
        alice = await add_user(session, name="alice")
    else:
        alice = await ensure_bootstrap_owner(session, UserStore())
    bob = await add_user(session, name="bob")

    helper = await add_agent(session, name="helper", owner_id=alice.id)
    helper.addressing_policy = _POLICIES[situation.answers]()
    helper.can_manage_agents = situation.manages != "the agent may not"
    peer = await add_agent(session, name="peer", owner_id=alice.id)
    peer.addressing_policy = owner_only_policy([]).model_dump()
    if situation.open_door:
        open_door = await add_agent(session, name="open-door", owner_id=alice.id)
        open_door.addressing_policy = None
    bobs_bot = await add_agent(session, name="bobs-bot", owner_id=bob.id)
    other_workspace = Tenant(slug="elsewhere", name="Elsewhere")
    session.add(other_workspace)
    await session.flush()

    session.add(
        Room(
            id=_ALICES_ROOM,
            tenant_id=require_tenant_id(),
            name="alice's",
            description="",
            transport_room_id="!alices:local",
            owner_id=alice.id,
        )
    )
    await session.flush()
    wearers = {"helper": helper.id, "peer": peer.id, "bobs-bot": bobs_bot.id}
    for slug, wearer in _WORN_BY.items():
        skill = Skill(
            tenant_id=require_tenant_id(),
            slug=slug,
            title=slug,
            description="A skill.",
            owner_id=alice.id,
            read_visibility="public" if slug in _ALICES_SHARED else "private",
        )
        await _add_skill(session, skill)
        if wearer is not None:
            await SkillStore().attach_to_agent(session, wearers[wearer], skill.id)
        if slug == "on-room":
            await SkillStore().attach_to_room(session, _ALICES_ROOM, skill.id, alice.id)
    await _add_bobs_skills(session, bob.id, here=True)

    caller = await _seed_turns(session, situation.turn, helper, peer, alice, bob)
    context = CallContext(agent_id=helper.id, session_key=None, session=caller)
    return context, alice.id, bob.id, other_workspace.id


def _under_a_controller(room_id: str | None) -> CallerSession:
    """The session a call is made from on a host a controller runs: the call
    names the room it is for, and the session is the controller's own."""
    return CallerSession(
        id="holder",
        host_id="host-1",
        epoch="e1",
        room_id=room_id,
        placed_by_controller=True,
    )


async def _seed_turns(
    session: AsyncSession,
    turn: str,
    helper: Agent,
    peer: Agent,
    alice: User,
    bob: User,
) -> CallerSession | None:
    """The turns `helper` has under way, and the session the call names."""
    if turn == "no session":
        return None
    room = Room(
        tenant_id=require_tenant_id(),
        name="shared",
        description="",
        transport_room_id="!shared:local",
        owner_id=alice.id,
    )
    session.add(room)
    await session.flush()
    from_alice = await add_member_client(session, alice)
    from_bob = await add_member_client(session, bob)

    async def said(
        sender: str, for_whom: User | None = None, spoken_by: Agent | None = None
    ) -> str:
        return await add_room_message(
            session, room.id, sender, on_behalf_of=for_whom, spoken_by=spoken_by
        )

    async def answering(message: str | None, session_id: str, **how: Any) -> None:
        await add_turn_under_way(
            session,
            agent_id=helper.id,
            session_id=session_id,
            room_id=room.id,
            message_id=message,
            **how,
        )

    over_half_an_hour_ago = datetime.now(UTC) - timedelta(minutes=31)
    if turn in ("the owner's", "someone else's", "a session with no turn"):
        await answering(await said(from_alice), "alices")
        await answering(await said(from_bob), "bobs")
        names = {"the owner's": "alices", "someone else's": "bobs"}
        return caller_session(names.get(turn, "idle"), room.id)
    if turn == "someone else's beside the owner's, one room under a controller":
        await answering(await said(from_alice), "alices")
        await answering(await said(from_bob), "bobs")
        return _under_a_controller(room.id)
    if turn == "stale, one room under a controller":
        await answering(await said(from_bob), "bobs", updated_at=over_half_an_hour_ago)
        await answering(await said(from_alice), "alices", status="queued")
        return _under_a_controller(room.id)
    if turn == "under a controller, no room":
        # The owner's turn is there, in the controller's own session and in
        # the room, and the call still cannot be laid to it.
        await answering(await said(from_alice), "holder")
        return _under_a_controller(None)
    if turn == "the owner's agent's":
        await answering(await said("@peer:test"), "one")
    elif turn == "someone else's agent's":
        await answering(await said("@bobs-bot:test"), "one")
    elif turn == "Switch's, for the owner's agent":
        from_switch = await add_platform_client(session)
        await answering(await said(from_switch, alice, spoken_by=peer), "one")
    elif turn.startswith("Switch's, for "):
        for_whom = {"the owner": alice, "someone else": bob, "nobody": None}
        from_switch = await add_platform_client(session)
        await answering(
            await said(from_switch, for_whom[turn.removeprefix("Switch's, for ")]),
            "one",
        )
    elif turn == "someone else's, marked for the owner":
        await answering(await said(from_bob, alice), "one")
    elif turn == "a stranger's":
        await answering(await said("@stranger:test"), "one")
    elif turn == "the owner's, joined by someone else":
        await answering(await said(from_alice), "one")
        await add_message_sent_into_turn(
            session,
            agent_id=helper.id,
            session_id="one",
            room_id=room.id,
            message_id=await said(from_bob),
        )
    elif turn == "the owner's, someone else's queued":
        await answering(await said(from_alice), "one", turn_id="alices")
        await answering(await said(from_bob), "one", turn_id="bobs", status="queued")
    elif turn == "no message":
        await answering(None, "one")
    elif turn == "a missing message":
        await answering("$evt-not-held", "one")
    elif turn == "stale, one session":
        await answering(
            await said(from_bob),
            "one",
            turn_id="bobs",
            updated_at=over_half_an_hour_ago,
        )
        await answering(
            await said(from_alice), "one", turn_id="alices", status="queued"
        )
    else:
        raise AssertionError(f"no such turn: {turn}")
    return caller_session("one", room.id)


# ── The table ────────────────────────────────────────────────────────────────


@pytest.fixture
def notifier() -> Iterator[RecordingNotifier]:
    told = RecordingNotifier()
    set_skills_change_notifier(told)  # type: ignore[arg-type]
    try:
        yield told
    finally:
        set_skills_change_notifier(None)
        disable_agent_management()


@pytest.mark.property("skills.owner-turn-only")
@pytest.mark.property("skills.shared-stays-in-workspace")
@pytest.mark.parametrize("situation", _SITUATIONS, ids=str)
async def test_a_skill_tool_acts_only_when_the_owner_asked(
    session_factory: async_sessionmaker[AsyncSession],
    notifier: RecordingNotifier,
    situation: _Situation,
) -> None:
    context = await _seed(session_factory, situation)
    init_operations_protocol(FakeProtocol(session_factory))  # type: ignore[arg-type]
    if situation.manages == "not on for the server":
        disable_agent_management()
    elif situation.manages == "not on for the workspace":
        enable_agent_management(
            object(),  # type: ignore[arg-type]
            workspace_allowed=lambda _tenant: False,
            restricted=True,
        )
    else:
        enable_agent_management(object())  # type: ignore[arg-type]

    operations = declared_operations()
    # Every cell of the row is tried, so that a failure shows the whole row.
    wrong: list[str] = []
    now = await _held(session_factory, notifier)
    # The skills a call is to be kept from are there to be found.
    assert _BOBS_NAMES <= set(now.texts)
    with call_context(context):
        for call in _CALLS:
            expected = _refusal(situation, call)
            was = now
            answer, got = None, None
            try:
                answer = await operations[call.operation].fn(**call.arguments)
            except (PermissionError, ValueError) as refused:
                got = (type(refused), str(refused))
            now = await _held(session_factory, notifier)
            if got != expected:
                wrong.append(
                    f"{call}: expected {expected or 'to go through'}, got {got or 'through'}"
                )
            elif got is not None and now != was:
                wrong.append(f"{call}: refused, and wrote all the same")
            elif got is None:
                assert call.shows is not None and answer is not None
                if not call.shows(answer, was, now):
                    wrong.append(f"{call}: went through and did not do it: {answer}")
    assert not wrong, "\n".join(wrong)
