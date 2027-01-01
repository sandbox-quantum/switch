from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlencode

from pydantic import ValidationError
from sqlalchemy import select

from switch_core import room_admins, room_policy
from switch_core.agent_display_name import (
    agent_label,
    agent_label_with_identifier,
    label_after_rename,
)
from switch_core.agent_exposure import others_can_address
from switch_core.aliases import (
    AliasError,
    check_alias_collisions,
    validate_alias_format,
)
from switch_core.authz import Principal, can_manage, can_oversee, owns
from switch_core.box_cluster import on_box
from switch_core.bridges.agent.agent_change_requests import (
    CONFIRM_COMMAND,
    apply_change_request,
    confirm_with,
    ended_text,
    made_result,
    owner_can_reply,
    record_confirmed,
    reopen_refusal,
    room_settings_lines,
    settled_extra,
    suspension_refusal,
    waiting_text,
)
from switch_core.bridges.agent.protocol.agent_core import (
    AgentExistsError,
    AgentRenameRefused,
)
from switch_core.bridges.agent.protocol.agent_detail import (
    agent_default_provider,
    model_summary,
)
from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementRefused,
)
from switch_core.bridges.agent.protocol.statuses import compute_agent_statuses
from switch_core.bridges.agent.protocol.types import (
    AgentEvent,
    AgentStatus,
    CommandPayload,
)
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.chat_account_links import (
    LINK_USAGE,
    confirm_with_code,
    strip_quotes,
    unlink_account,
)
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.clients.agent_admin import (
    CHANGE_CONFIRM_SECONDS,
    ChangeRequest,
    OutdatedChangeRequest,
)
from switch_core.clients.mentions import mention_tokens as _mention_tokens
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    CollaborationBridge,
    ExternalUser,
    Message,
    Room,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_runtime_state_store import AgentRuntimeStateStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.room_store import auto_route_fallback_in
from switch_core.db.stores.session_activity_store import (
    CANCELLABLE_TURN_STATUSES,
    RETRYABLE_TURN_STATUSES,
    AgentSessionActivityStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.decision.room import (
    AutoRouteRefused,
    RoomRoutingState,
    describe_mode,
    room_agent,
    room_routing_state,
    set_auto_route_fallback,
    set_room_routing,
)
from switch_core.decision.routing import RoutingMode
from switch_core.delivery.addressing import (
    AddressingResolver,
    SenderPrincipal,
)
from switch_core.delivery.conversation import UntaggedReach
from switch_core.events import CommandEvent
from switch_core.platform_access import administers_on_record
from switch_core.room_agent_settings import (
    RoomAgentSettings,
    merged_direct_settings,
)
from switch_core.room_invites import chat_invite_refusal
from switch_core.room_policy import RoomAction, RoomCaller, RoomDecision
from switch_core.room_service import names_the_owner
from switch_core.session_activity.usage_report import usage_report
from switch_core.telemetry.attribution import Attribution, Source, chat_account_key
from switch_core.telemetry.service import emit_safely_as
from switch_core.transport import RoomRef

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.clients.command_consumer import CommandConsumer
    from switch_core.clients.room_meta import RoomMeta
    from switch_core.delivery.recipient import AgentRecipient

logger = logging.getLogger(__name__)


#: Content key on an agent's join greeting, so a bridge can say how to reach
#: the agent where the room's own line would not work (a Telegram group the
#: bot sees only replies and commands in).
AGENT_GREETING_KEY = "com.switch.agent_greeting"

AGENT_GREETINGS = [
    "Hey there! Tag @{name} if you need me.",
    "Hi! Mention @{name} to get my attention.",
    "Hello! I'm ready — just tag @{name} when you need me.",
    "Hey! Ping @{name} and I'll jump in.",
    "Hi! I'm here to help — mention @{name} anytime.",
    "Hello! Tag @{name} to loop me in.",
    "Hey! I'm on standby — @{name} to get started.",
    "Hi there! Just @{name} me when you're ready.",
]


def agent_greeting(name: str, reach: UntaggedReach) -> str:
    """What an agent says as it joins a shared room, true to how a message
    that tags nobody reaches it there now. `name` is the handle people tag."""
    if reach is UntaggedReach.EVERY_MESSAGE:
        return (
            f"Hi! I'm {name}. Every message here that tags nobody comes to me, "
            "so there's no need to tag me."
        )
    if reach is UntaggedReach.WHILE_ONE_TO_ONE:
        return (
            f"Hi! I'm {name}. While it's just you and me here, write here and "
            f"I'll answer, no need to tag me. Once others join, tag @{name}."
        )
    return random.choice(AGENT_GREETINGS).format(name=name)


CommandHandler = Callable[
    ["AgentRecipient", RoomRef, CommandEvent, bool], Awaitable[None]
]
# (client, args, room_id) -> whether THIS agent is addressed by the command.
# Targeting is a per-command policy (see Command.addressed) rather than a fixed
# rule in on_command, so a command like `reset` can interpret its args its
# own way.
CommandTargeting = Callable[["AgentRecipient", str, str], Awaitable[bool]]
# (host, room, event, meta) -> None. An admin-side usage check run by the
# always-present admin client BEFORE agents act on a command. It posts a
# system message when the command is misused (bad/missing target) and does
# nothing when usage is valid; it never executes the command itself.
CommandAdminCheck = Callable[
    ["CommandConsumer", RoomRef, CommandEvent, "RoomMeta"], Awaitable[None]
]
# (client, room, event) -> what a command that queues itself for the agent
# does for this agent, decided as the command's row is written.
CommandDecider = Callable[
    ["AgentRecipient", RoomRef, CommandEvent], Awaitable["ControlDecision"]
]


async def _addressed_by_name_or_role(
    client: AgentRecipient, args: str, room_id: str
) -> bool:
    """Default command targeting.

    No `@` in args → addressed to everyone. Otherwise this agent is addressed
    only when its own `@name` (matched at a full-token boundary), its room
    `@alias`, or an `@role` it currently holds appears in args.
    """
    if "@" not in args:
        return True
    if client._args_tag_my_name(args):
        return True
    async with client.session_factory() as session:
        if await client._text_tags_my_alias(session, args, room_id):
            return True
        return await client._text_tags_my_role(session, args, room_id)


async def _addressed_by_required_first_mention(
    client: AgentRecipient, args: str, room_id: str
) -> bool:
    """Targeting for a command that needs a target: only the FIRST `@token`
    addresses an agent (by name or by a role it holds), and a missing target
    addresses no one. Used by `!reset`, where a bare `!reset` must not
    silently reset every agent in the room — resetting all agents is the
    separate, explicit `!reset-all-agents` command.
    """
    tokens = _mention_tokens(args)
    if not tokens:
        return False
    return await _first_token_is_me(client, tokens[0], room_id)


async def _addressed_everyone(client: AgentRecipient, args: str, room_id: str) -> bool:
    """Targeting for room-wide control commands (`!reset-all-agents`): every
    agent is addressed regardless of args, so the command always fans out to
    the whole room."""
    return True


async def _first_token_is_me(client: AgentRecipient, first: str, room_id: str) -> bool:
    """Whether `@first` names this agent — by name, room alias, or a held role."""
    if client._args_tag_my_name(f"@{first}"):
        return True
    async with client.session_factory() as session:
        if await client._text_tags_my_alias(session, f"@{first}", room_id):
            return True
        return await client._text_tags_my_role(session, f"@{first}", room_id)


async def _check_control_target(
    host: CommandConsumer, room: RoomRef, event: CommandEvent, meta: RoomMeta
) -> None:
    """Admin-side usage feedback for a target-required control command.

    Posts a system message when a control command (`!reset` / `!compact` /
    `!interrupt`) is used with no target, or with a first `@token` that names
    no agent, alias, or role in the room — cases that would otherwise address
    no agent and leave the user with a silent no-op. Valid usage posts nothing;
    the agents themselves handle execution.
    """
    tokens = _mention_tokens(event.args)
    if not tokens:
        await _reply(
            host,
            room,
            event,
            f"`!{event.command}` needs a target — e.g. `!{event.command} @agent-name` "
            f"or `!{event.command} @role`. To act on every agent in the room, use "
            f"`!{event.command}-all-agents`.",
        )
        return

    target = tokens[0]
    async with host.session_factory() as session:
        agent_ids = await host._room_store.get_agent_ids(session, meta.room_id)
        names: list[str] = []
        for aid in agent_ids:
            agent = await host._agent_store.get(session, aid)
            if agent is not None:
                names.append(agent.name)
        aliases = await host._room_store.list_aliases(session, meta.room_id)
        roles = await host._room_role_store.list_roles(session, meta.room_id)

    target_lc = target.lower()
    known = (
        target_lc in {n.lower() for n in names}
        or target_lc in {a.lower() for a in aliases.values()}
        or target_lc in {r.name.lower() for r in roles}
    )
    if known:
        return

    await _reply(
        host,
        room,
        event,
        f"`@{target}` is not an agent or role in this room. Run `!list-agents` "
        "to see the agents here, or `!roles` for the roles.",
    )


@dataclass(frozen=True)
class CommandArg:
    """One positional argument of a command, declared for bridges that need it.

    The `!` path does not read this: it free-text parses `event.args` exactly as
    it always has, and every handler still pulls its arguments out of that
    string via `_mention_tokens`. The spec exists for platforms whose native
    commands are *registered* with a declared signature — Discord application
    commands — so the argument surface is described once, here, instead of
    being restated per bridge and drifting from the handlers.

    Every argument declared today is a mention-style token (`@agent`, `@role`,
    `@alias`) matching `mentions.NAME_CHAR`, so a bridge can round-trip a
    declared value back into the positional `args` string the handlers parse.
    The one exception is `free_text`: the last argument may take the rest of
    the line as written, spaces and all (a display name), and a bridge passes
    it through untouched.

    `name` is what the user sees as the field label on platforms that render
    one, so it must be lowercase and match Discord's `^[-_a-z0-9]{1,32}$`.

    `names_agent` marks an argument whose value is an agent's name (or may
    be), so a platform that suggests values as they are typed offers the
    agents. A suggestion only: whatever is typed is still taken.
    """

    name: str
    description: str
    required: bool
    free_text: bool = False
    names_agent: bool = False


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    handler: CommandHandler | None = None
    # Declared positional arguments, in the order the handlers parse them out
    # of `args`. Empty for the many commands that take none. Only consumed by
    # bridges that register native commands (see CommandArg).
    args_spec: tuple[CommandArg, ...] = ()
    # (client, args, room_id) -> bool. Whether this agent is addressed. Default:
    # name- or held-role match (or everyone when no `@`).
    addressed: CommandTargeting = field(default=_addressed_by_name_or_role)
    # If True, dispatch_command returns False so the event is also enqueued to the agent.
    forward_to_agent: bool = False
    # If True, omitted from the !help listing.
    hidden: bool = False
    # Optional admin-side usage check. Run by the admin client before agents
    # act, so a misused command (e.g. a control command with an unknown or
    # missing target) gets a system message instead of a silent no-op.
    admin_check: CommandAdminCheck | None = None
    # If True, the always-present admin client owns this command: it parses,
    # executes, and renders the result as an admin/system message. Agents ignore
    # it. If False, the command is handled by the agents themselves (e.g.
    # `!reset`, `!agents-greet`), which answer in their own voice.
    admin_owned: bool = False
    # Set for a command that is queued for the agent (the session controls).
    # The router decides it in the transaction that writes the command and
    # stores what is queued with it, so the agent gets the command before
    # anything written after it; `handler` runs it outside the router.
    decide: CommandDecider | None = None
    # The feature flag a server must have on for the command to exist there
    # (`commands_for`). Off, it is missing from `!help` and every native
    # command list, and using it gets "Unknown command".
    flag: str | None = None
    # For the people who run the room rather than everyone in it: it changes
    # who runs the room or is in it, acts on every agent in the room at once,
    # or deletes an agent everywhere. A platform that can keep a native
    # command out of ordinary members' menus (Discord's default member
    # permissions) does. Only the menu changes: Switch decides who may run it
    # either way, and `!help` lists it for everyone.
    managers_only: bool = False


# ── Handlers ──────────────────────────────────────────────────────────────────


# Room controls name the session's current generation and turn by this rather
# than by id: Switch keeps neither, and the host fills in its own.
CURRENT = "current"

_CONTROL_BODIES: dict[str, dict[str, str]] = {
    "reset": {"type": "session.reset"},
    "compact": {"type": "session.compact"},
    "interrupt": {"type": "turn.interrupt", "turnId": CURRENT},
    "cancel": {"type": "turn.cancel", "turnId": CURRENT},
}


def retry_target(args: str) -> str | None:
    """The message a `!retry @agent <message id>` names: the token after the target."""
    tokens = args.split()
    return tokens[1] if len(tokens) > 1 and tokens[0].startswith("@") else None


def cancel_target(args: str) -> str | None:
    """The message a `!cancel @agent [message id]` names, if specified."""
    tokens = args.split()
    return tokens[1] if len(tokens) > 1 and tokens[0].startswith("@") else None


def room_control_frame(
    *,
    agent_id: str,
    session_id: str | None,
    room_id: str,
    action: str,
    actor_id: str,
    message_id: str,
    thread_id: str | None,
    surface: str,
    requester_name: str,
    direct: bool,
    target_message_id: str | None,
) -> dict[str, object]:
    """The `session_command` frame a room control is relayed as.

    Beside the contract command it names who asked, as the room knows them,
    so the session can answer that person once the control has applied, and
    whether the room is a direct chat, where a reset is meant to leave the
    session with none of the conversation.
    `session_id` is None for a controller-backed agent, whose controller
    picks the session from the room. `target_message_id` is the message a
    `retry` runs again, and None for every other control.
    """
    if action == "retry":
        if target_message_id is None:
            raise ValueError("a retry names the message to run again")
        body: dict[str, str] | None = {
            "type": "message.retry",
            "messageId": target_message_id,
        }
    elif action == "cancel":
        body = {
            "type": "turn.cancel",
            "turnId": CURRENT,
        }
        if target_message_id is not None:
            body["messageId"] = target_message_id
    else:
        body = _CONTROL_BODIES.get(action)
    if body is None:
        raise ValueError(f"{action} is not a room control")
    frame = _control_frame(
        command_id=str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"sdk-control:{agent_id}:{room_id}:{message_id}:{action}",
            )
        ),
        session_id=session_id,
        room_id=room_id,
        actor_id=actor_id,
        message_id=message_id,
        thread_id=thread_id,
        surface=surface,
        body=body,
    )
    frame["requesterName"] = requester_name
    frame["direct"] = direct
    return frame


def stop_control_frame(
    *,
    agent_id: str,
    session_id: str,
    room_id: str,
    actor_id: str,
    message_ref: str,
    turn_id: str,
    thread_id: str | None,
    surface: str,
) -> dict[str, object]:
    """The frame a press on a platform's Stop control is relayed as: `!interrupt`.

    Keyed by the control pressed — the message it is on and the turn it named
    when drawn — so pressing it twice is one command, while the same message
    offering to stop a later turn is another. No Switch message did the
    asking, so the origin names none.
    """
    return _control_frame(
        command_id=str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"sdk-stop:{agent_id}:{room_id}:{message_ref}:{turn_id}",
            )
        ),
        session_id=session_id,
        room_id=room_id,
        actor_id=actor_id,
        message_id=None,
        thread_id=thread_id,
        surface=surface,
        body=_CONTROL_BODIES["interrupt"],
    )


def _control_frame(
    *,
    command_id: str,
    session_id: str | None,
    room_id: str,
    actor_id: str,
    message_id: str | None,
    thread_id: str | None,
    surface: str,
    body: dict[str, str],
) -> dict[str, object]:
    return {
        "contractVersion": 1,
        "commandId": command_id,
        "sessionId": session_id,
        "epoch": CURRENT,
        "origin": {
            "surface": surface,
            "actorId": actor_id,
            "roomId": room_id,
            "threadId": thread_id,
            "messageId": message_id,
        },
        "body": dict(body),
    }


async def _room_surface(client: AgentRecipient, room_id: str) -> str:
    """The platform a room is bridged to, as a contract surface."""
    async with client.session_factory() as db:
        room = await db.get(Room, room_id)
        bridge = (
            await db.get(CollaborationBridge, room.bridge_id)
            if room is not None and room.bridge_id
            else None
        )
    return bridge.type if bridge is not None else "switch-web"


async def _reply(
    client: AgentRecipient | CommandConsumer,
    room: RoomRef,
    event: CommandEvent,
    body: str,
    *,
    format: Literal["text", "markdown"] = "markdown",
    extra_content: dict[str, object] | None = None,
) -> None:
    """Post a command result threaded under the originating command message.

    Every command's output goes through here so it lands as a reply in the
    command's thread (carrying `event.thread_id` as the thread root) rather
    than at the channel root. A None thread_id (synthetic/legacy command
    events) falls back to a top-level message.

    The result is posted via the host's `reply_command`: the admin client
    stamps it as an admin/system message (so it renders natively per bridge),
    while an agent answers in its own voice.
    """
    await client.reply_command(
        room.room_id,
        body,
        format=format,
        thread_root_id=event.thread_id,
        extra_content=extra_content,
    )


async def _reply_room_changed(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, body: str
) -> None:
    """`_reply` for a command that changed the room, marked as such: a
    platform that answered the command privately (Teams' `/` menu) then tells
    the room who made the change, which everyone can see."""
    await cast("CommandConsumer", client).reply_command(
        room.room_id,
        body,
        thread_root_id=event.thread_id,
        message_type=AdminMessageType.ROOM_CHANGE,
    )


# How `!help` opens, so a platform can recognise its answer and add what is
# true there alone (Discord's Apps menu).
HELP_HEADING = "**Available commands:**"


async def _cmd_help(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    lines = [HELP_HEADING]
    for cmd in commands_for(cast("CommandConsumer", client).feature_flags):
        if cmd.hidden:
            continue
        lines.append(f"- `!{cmd.name}` — {cmd.description}")
    await _reply(client, room, event, "\n".join(lines))


@dataclass(frozen=True)
class ControlTexts:
    """What a session-control command says in the room for each outcome."""

    ack: str
    unsupported: str
    # No live session in the room at all.
    no_live_session: str
    # A live session that cannot be controlled from here, e.g. one not
    # started from Switch Console.
    no_session: str


@dataclass(frozen=True)
class ControlDecision:
    """What a session-control command does for one agent.

    `queued` is the command to queue for the agent's controller, None when
    nothing is queued. The router stores it as an own event in the
    transaction that writes the command, so a message written after the
    command reaches the agent after it. `answer` is what is said in the room,
    or relayed to a session, once the command has committed.
    """

    queued: CommandPayload | None
    answer: Callable[[], Awaitable[None]] | None


async def _retry_refusal(
    client: AgentRecipient,
    room_id: str,
    event: CommandEvent,
    agent: Agent,
    message_id: str,
) -> str | None:
    """Why a typed `!retry` may not run, or None: the rules Switch Console's
    Retry is held to (`ChatService._require_retryable`), whichever way the
    command arrives. The message must be in this room, sent by whoever asks
    or asked by someone who manages the room, and the agent's turn for it
    must have ended in an error or been interrupted."""
    async with client.session_factory() as session:
        message = (
            await session.execute(
                select(Message).where(
                    Message.room_id == room_id, Message.transport_event_id == message_id
                )
            )
        ).scalar_one_or_none()
        if message is None:
            return "Could not retry: that message is not in this room."
        if message.sender_id != event.user_id and not await _manages_room(
            client, session, room_id, event.user_id, "retry"
        ):
            return (
                "Could not retry: only whoever sent that message, or someone who "
                "manages the room, can retry it."
            )
        turn = await AgentSessionActivityStore().turn_for_message(
            session, agent.id, room_id, message_id
        )
    if turn is None or turn.status not in RETRYABLE_TURN_STATUSES:
        return (
            f"Could not retry: {agent.name} has no failed or interrupted turn for "
            "that message."
        )
    return None


async def _cancel_refusal(
    client: AgentRecipient,
    room_id: str,
    event: CommandEvent,
    agent: Agent,
    message_id: str | None,
) -> tuple[str | None, AgentSessionActivityItem | None]:
    """Why a typed `!cancel` may not run, or (None, turn): the message must be
    in this room, sent by whoever asks or asked by someone who manages the room,
    and the agent's turn for it must be queued and unstarted."""
    store = AgentSessionActivityStore()
    async with client.session_factory() as session:
        if message_id:
            message = (
                await session.execute(
                    select(Message).where(
                        Message.room_id == room_id,
                        Message.transport_event_id == message_id,
                    )
                )
            ).scalar_one_or_none()
            if message is None:
                return "Could not cancel: that message is not in this room.", None
            if message.sender_id != event.user_id and not await _manages_room(
                client, session, room_id, event.user_id
            ):
                return (
                    "Could not cancel: only whoever sent that message, or someone who "
                    "manages the room, can cancel it.",
                    None,
                )
            turn = await store.turn_for_message(session, agent.id, room_id, message_id)
        else:
            turn = await store.newest_queued_turn(session, agent.id, room_id)
            if turn is None:
                running = await store.newest_running_turn(session, agent.id)
                if running and running.room_id == room_id:
                    return (
                        f"Could not cancel: {agent.name} has already started working on that turn. "
                        f"Use `!interrupt @{agent.name}` to stop a running turn.",
                        None,
                    )
                return (
                    f"Could not cancel: {agent.name} has no queued message waiting to be processed.",
                    None,
                )
            if turn.message_id:
                msg = (
                    await session.execute(
                        select(Message).where(
                            Message.room_id == room_id,
                            Message.transport_event_id == turn.message_id,
                        )
                    )
                ).scalar_one_or_none()
                if msg and msg.sender_id != event.user_id and not await _manages_room(
                    client, session, room_id, event.user_id
                ):
                    return (
                        "Could not cancel: only whoever sent that message, or someone who "
                        "manages the room, can cancel it.",
                        None,
                    )

    if turn is None:
        return f"Could not cancel: {agent.name} has no turn for that message.", None
    if turn.status == "running":
        return (
            f"Could not cancel: {agent.name} has already started working on that message. "
            f"Use `!interrupt @{agent.name}` to stop a running turn.",
            None,
        )
    if turn.status not in CANCELLABLE_TURN_STATUSES:
        return (
            f"Could not cancel: {agent.name} has no queued message waiting to be processed.",
            None,
        )
    return None, turn


async def _manages_room(
    client: AgentRecipient,
    session: AsyncSession,
    room_id: str,
    sender: str,
    command: str,
) -> bool:
    """Whether the Switch user behind `sender` owns the room or is the
    operator; administering the workspace is not enough. `command` names the
    chat command in the operator's audit record."""
    principal = await client._addressing.resolve_sender(session, sender)
    if principal is None or principal.kind != "user":
        return False
    room = await session.get(Room, room_id)
    users = UserStore()
    for user_id in principal.user_ids:
        if room is not None and room.owner_id == user_id:
            return True
        user = await session.get(User, user_id)
        if (
            user is not None
            and user.role == "admin"
            and await administers_on_record(
                session,
                client.session_factory,
                users,
                user,
                target_type="room",
                target_id=room_id,
                details={"event": "chat_command", "command": command},
            )
        ):
            return True
    return False


async def _decide_control_command(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    command: str,
    texts: ControlTexts,
) -> ControlDecision:
    """Shared logic for the session-control commands (reset/compact/interrupt).

    Resolves the agent's declared capability level for `command` from its
    integration profile, then — for `session_dependent` — checks that a live
    session actually reports it can execute the command (via its runtime-state
    control capabilities). When actionable, acknowledges in the room and queues
    a `command` event for the agent's controller (e.g. Switch Console) to execute.

    Everything here is a read; what it decides to say or relay is left to
    `ControlDecision.answer`.
    """

    def say(body: str) -> ControlDecision:
        async def answer() -> None:
            await _reply(client, room, event, body)

        return ControlDecision(queued=None, answer=answer)

    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        return ControlDecision(queued=None, answer=None)
    async with client.session_factory() as session:
        agent = await client._fresh_agent(session)
        if event.command.endswith("-all-agents") and not await _manages_room(
            client, session, meta.room_id, event.user_id, event.command
        ):
            return say(
                f"Could not {command}: only someone who manages the room can run `!{event.command}`."
            )
    # A session that connected to this room takes the command itself, over
    # its agent's controller. Nothing is queued: with no controller to relay
    # it to, the room is told so.
    # A controller-backed agent's sessions are placed with its controller,
    # which routes the command to the one working in this room. Switch does not
    # know which session that is, so the frame names none.
    controller_backed = client._connections.controllers.is_bound(agent.id)
    placed = client._connections.live_session_in_room(agent.id, meta.room_id)
    if placed is not None or controller_backed:
        if not event.message_id:
            return say(
                f"Could not send {command}: the room command has no stable message ID."
            )
        target = (
            retry_target(event.args)
            if command == "retry"
            else cancel_target(event.args)
            if command == "cancel"
            else None
        )
        target_turn: AgentSessionActivityItem | None = None
        if command == "cancel":
            refusal, target_turn = await _cancel_refusal(
                client, meta.room_id, event, agent, target
            )
            if refusal is not None:
                return say(refusal)
        elif command == "retry":
            if target is None:
                return say(
                    "Could not retry: the command names no message to run again."
                )
            refusal = await _retry_refusal(client, meta.room_id, event, agent, target)
            if refusal is not None:
                return say(refusal)
        frame = room_control_frame(
            agent_id=agent.id,
            session_id=placed,
            room_id=meta.room_id,
            action=command,
            actor_id=event.user_id,
            message_id=event.message_id,
            thread_id=event.thread_id,
            surface=await _room_surface(client, meta.room_id),
            requester_name=event.user_name,
            direct=meta.channel_type == "direct",
            target_message_id=target,
        )

        # A controller's agent host says how a reset went once it knows: an
        # awake session, a resting one cleared, or one that couldn't be.
        # Said here as well, the room would read a reset that never happened.
        # Only a box's agent host tells; a person's own computer keeps
        # upstream's acknowledgement.
        box_tells = (
            controller_backed and command == "reset" and await _on_box(client, agent.id)
        )
        if box_tells:
            frame["roomTold"] = False

        async def relay() -> None:
            if command == "cancel" and target_turn is not None:
                async with client.session_factory() as session:
                    await AgentSessionActivityStore().cancel_turn(
                        session, agent.id, meta.room_id, target_turn.turn_id
                    )
                    await session.commit()
            if client._connections.relay_session_command(agent.id, frame):
                await _report_session_control(client, event, command)
                if not box_tells:
                    await _reply(client, room, event, texts.ack)
                return
            if command == "cancel":
                await _reply(client, room, event, texts.ack)
                return
            await _reply(
                client,
                room,
                event,
                RESET_NOT_SENT
                if box_tells
                else f"Could not send {command}: the agent's controller is not connected to Switch.",
            )

        return ControlDecision(queued=None, answer=relay)
    profile = agent.integration_profile or {}
    level = (profile.get("command_capabilities") or {}).get(command, "unsupported")

    if level == "unsupported":
        return say(texts.unsupported)

    role: str | None = None
    if level == "session_dependent":
        async with client.session_factory() as session:
            statuses = await compute_agent_statuses(
                session,
                [agent],
                meta.room_id,
                client._agent_session_store,
                client._connections,
            )
            runtime = await AgentRuntimeStateStore().get(
                session, agent.id, meta.room_id
            )
            # `reset`/`compact` drop or condense the session's context, so the
            # controller reconnects it to this room and re-assumes the role it
            # held. Resolve that role now (the lease survives) and pass it as the
            # command args so the controller can fold it into the reconnect
            # prompt.
            role = await client._room_role_store.agent_room_role(
                session,
                meta.room_id,
                agent.id,
                client._connections.live_connection_ids(),
            )
        live = statuses.get(agent.id) == AgentStatus.LIVE
        caps = (runtime.control_capabilities or {}) if runtime else {}
        if not live:
            return say(texts.no_live_session)
        if not caps.get(command):
            return say(texts.no_session)

    args = event.args
    if command in ("reset", "compact"):
        args = role or ""

    async def acknowledge() -> None:
        await _report_session_control(client, event, command)
        await _reply(client, room, event, texts.ack)

    return ControlDecision(
        queued=CommandPayload(
            command=command,
            args=args,
            user_id=event.user_id,
            user_name=event.user_name,
            thread_id=event.thread_id,
        ),
        answer=acknowledge,
    )


async def _report_session_control(
    client: AgentRecipient, event: CommandEvent, action: str
) -> None:
    """`session_control` for a control that reached the agent's session, once
    per agent it reached (`!reset-all-agents` reaches each). From a Switch
    Console chat when a person's Console member client sent it, which is how
    the chat's Retry and Stop and anything typed there arrive; from a room
    otherwise. As the person who sent it, when Switch knows their account."""
    telemetry = client.telemetry
    if telemetry is None or not telemetry.enabled:
        return
    via: Literal["room", "console_chat"] = "room"
    source: Source = "messaging_app"
    person: str | None = None
    chat_account: str | None = None
    try:
        async with tenant_session(client.session_factory, client.tenant_id) as session:
            sender = await ClientStore().get_by_transport_user_id(
                session, event.user_id
            )
            if sender is not None and sender.type == MEMBER_CLIENT_TYPE:
                via, source, person = "console_chat", "console", sender.user_id
            elif sender is not None:
                account = await client._external_user_store.get_by_client_id(
                    session, sender.id
                )
                if account is not None:
                    chat_account = chat_account_key(
                        account.bridge_id, account.external_user_id
                    )
                    claimants = await client._external_user_store.verified_claimant_ids(
                        session, account.id
                    )
                    person = claimants[0] if len(claimants) == 1 else None
    except Exception:
        logger.warning(
            "Could not read who sent !%s in room %s; its telemetry has no person.",
            event.command,
            client._meta.room_id,
            exc_info=True,
        )
    emit_safely_as(
        telemetry,
        "session_control",
        Attribution(source=source, person=person, chat_account=chat_account),
        {
            "action": action,
            "via": via,
            "all_agents": event.command.endswith("-all-agents"),
        },
    )


async def _dispatch_control_command(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    command: str,
    texts: ControlTexts,
) -> None:
    """Decide a session-control command and carry it out at once: answer in
    the room, then queue the command for the agent in a transaction of its
    own. For a command run outside the router; the router stores what is
    queued with the command's row instead (`AgentRecipient.decide_command`)."""
    decision = await _decide_control_command(client, room, event, command, texts)
    if decision.answer is not None:
        await decision.answer()
    if decision.queued is None:
        return
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        return
    await client._event_buffer.enqueue(
        client.tenant_id,
        client.agent.id,
        meta.room_id,
        AgentEvent(
            type="command",
            room_id=meta.room_id,
            bridge_id=meta.bridge_id,
            channel_type=meta.channel_type,
            payload=decision.queued,
        ),
        room_seq=event.room_seq,
        message_key=event.message_id,
    )


async def _on_box(client: AgentRecipient, agent_id: str) -> bool:
    binding = client._connections.controllers.binding(agent_id)
    if binding is None:
        return False
    async with tenant_session(client.session_factory, client.tenant_id) as session:
        return await on_box(session, client.tenant_id, binding.controller_id)


# The agreed line for a reset that couldn't be done.
RESET_NOT_SENT = (
    "I couldn't reset my session. Send the command again in a minute, or ask "
    "my owner to restart me from Switch Console."
)

_RESET = ControlTexts(
    ack="Resetting my session — clearing context, then reconnecting to this room.",
    unsupported="My session can't be reset — this isn't supported for me.",
    no_live_session=(
        "I have no active session in this room, so there's nothing to reset."
    ),
    no_session=(
        "My session can't be reset from here — it wasn't started from "
        "Switch Console, so my operator needs to reset it manually (e.g. by "
        "restarting my session)."
    ),
)
_COMPACT = ControlTexts(
    ack="Compacting my session's context.",
    unsupported="I can't compact my session — this isn't supported for me.",
    no_live_session=(
        "I have no active session in this room, so there's nothing to compact."
    ),
    no_session=(
        "I can't compact from here — my session wasn't started from "
        "Switch Console, so my operator needs to compact it manually."
    ),
)
_INTERRUPT = ControlTexts(
    ack="Interrupted my current turn.",
    unsupported="I can't be interrupted — this isn't supported for me.",
    no_live_session=(
        "I have no active session in this room, so there's nothing to interrupt."
    ),
    no_session=(
        "I can't be interrupted from here — my session wasn't started from "
        "Switch Console, so my operator needs to interrupt it manually."
    ),
)


_RETRY = ControlTexts(
    ack="Trying that message again.",
    unsupported="I can't try a message again — this isn't supported for me.",
    no_live_session=(
        "I have no active session in this room, so there's nothing to try again."
    ),
    no_session=(
        "I can't try a message again from here — my session wasn't started "
        "from Switch Console."
    ),
)
_CANCEL = ControlTexts(
    ack="Cancelled the queued message.",
    unsupported="I can't cancel queued messages — this isn't supported for me.",
    no_live_session=(
        "I have no active session in this room, so there's nothing to cancel."
    ),
    no_session=(
        "I can't cancel from here — my session wasn't started from "
        "Switch Console."
    ),
)


async def _cmd_cancel(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    await _dispatch_control_command(client, room, event, "cancel", _CANCEL)


async def _decide_cancel(
    client: AgentRecipient, room: RoomRef, event: CommandEvent
) -> ControlDecision:
    return await _decide_control_command(client, room, event, "cancel", _CANCEL)


async def _cmd_retry(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    await _dispatch_control_command(client, room, event, "retry", _RETRY)


async def _decide_retry(
    client: AgentRecipient, room: RoomRef, event: CommandEvent
) -> ControlDecision:
    return await _decide_control_command(client, room, event, "retry", _RETRY)


async def _cmd_reset(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    await _dispatch_control_command(client, room, event, "reset", _RESET)


async def _decide_reset(
    client: AgentRecipient, room: RoomRef, event: CommandEvent
) -> ControlDecision:
    return await _decide_control_command(client, room, event, "reset", _RESET)


async def _cmd_compact(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    await _dispatch_control_command(client, room, event, "compact", _COMPACT)


async def _decide_compact(
    client: AgentRecipient, room: RoomRef, event: CommandEvent
) -> ControlDecision:
    return await _decide_control_command(client, room, event, "compact", _COMPACT)


async def _cmd_interrupt(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    await _dispatch_control_command(client, room, event, "interrupt", _INTERRUPT)


async def _decide_interrupt(
    client: AgentRecipient, room: RoomRef, event: CommandEvent
) -> ControlDecision:
    return await _decide_control_command(client, room, event, "interrupt", _INTERRUPT)


async def _cmd_list_room_agents(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        agent_ids = await client._room_store.get_agent_ids(session, meta.room_id)
        if not agent_ids:
            await _reply(client, room, event, "No agents in this room.")
            return

        lines = ["**Agents in this room:**"]
        for agent_id in agent_ids:
            agent = await client._agent_store.get(session, agent_id)
            if agent:
                desc = f" — {agent.description}" if agent.description else ""
                label = agent_label_with_identifier(agent.display_name, agent.name)
                lines.append(f"- **{label}**{desc}")

    await _reply(client, room, event, "\n".join(lines))


_ROUTING_USAGE = (
    "Usage: `!routing` to see how messages that tag nobody reach agents here, "
    "or `!routing auto`, `!routing follow-ups`, `!routing mentions`, "
    "`!routing one-agent @agent` or `!routing default` to change it."
)

# What `!routing` takes, and the mode each word sets; `default` (None)
# returns the room to its workspace's default.
_ROUTING_WORDS: dict[str, RoutingMode | None] = {
    "auto": RoutingMode.AUTO_ROUTE,
    "auto-route": RoutingMode.AUTO_ROUTE,
    "auto_route": RoutingMode.AUTO_ROUTE,
    "follow-ups": RoutingMode.FOLLOW_UPS,
    "follow_ups": RoutingMode.FOLLOW_UPS,
    "followups": RoutingMode.FOLLOW_UPS,
    "mentions": RoutingMode.MENTIONS_ONLY,
    "mentions-only": RoutingMode.MENTIONS_ONLY,
    "mentions_only": RoutingMode.MENTIONS_ONLY,
    "one-agent": RoutingMode.ONE_AGENT,
    "one_agent": RoutingMode.ONE_AGENT,
    "default": None,
}

_SOURCE_WORDS = {
    "own": "this room's own choice",
    "workspace_default": "the workspace default",
    "server_default": "the server default",
}


def _routing_explained(state: RoomRoutingState) -> str:
    mode = state.mode
    if mode is RoutingMode.AUTO_ROUTE:
        text = (
            "When a message tags nobody and no follow-up picks it up, Switch asks "
            "a decision service which agent should answer and sends the message "
            "to that agent, or to nobody. Replies in a thread are decided the "
            "same way, rather than going to the agent that spoke there last."
        )
        if state.fallback_agent_name is not None:
            text += (
                " While the decision service is failing, those messages go to "
                f"**{state.fallback_agent_name}**, the room's triage agent."
            )
        if not state.auto_route_available:
            text += (
                f" Auto-route can't act here right now, so the room works as "
                f"Follow-ups: {state.auto_route_reason}"
            )
        return text
    if mode is RoutingMode.FOLLOW_UPS:
        return (
            "A reply in an agent's thread, or your next message after an agent "
            "has just answered you, reaches that agent without an @. With one "
            "agent and only you here, every message reaches it."
        )
    if mode is RoutingMode.MENTIONS_ONLY:
        return "Agents only get messages that mention them."
    return (
        f"Every message here goes to **{state.agent_name or 'an agent no longer here'}** "
        "unless it mentions someone else."
    )


def _routing_reply(state: RoomRoutingState, *, changed: bool) -> str:
    mode = describe_mode(state.mode, state.agent_name)
    source = _SOURCE_WORDS[state.routing.source]
    lead = (
        f"Routing here is now **{mode}** ({source})."
        if changed
        else f"Routing here is **{mode}** ({source})."
    )
    return (
        f"{lead} {_routing_explained(state)} Change it with "
        "`!routing auto|follow-ups|mentions|one-agent @agent|default`."
    )


async def _show_routing(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, room_id: str
) -> None:
    host = cast("CommandConsumer", client)
    async with client.session_factory() as session:
        row = await session.get(Room, room_id)
        if row is None:
            await _reply(client, room, event, "Room not found.")
            return
        state = await room_routing_state(session, host._decision_availability, row)
    await _reply(client, room, event, _routing_reply(state, changed=False))


async def _set_routing(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    room_id: str,
    mode: RoutingMode | None,
    agent_token: str | None,
    *,
    command: str,
) -> None:
    """Set the room's routing for a command, reply with the mode it now has,
    or say why nothing was changed. `agent_token` names the One agent."""
    host = cast("CommandConsumer", client)
    availability = host._decision_availability
    async with client.session_factory() as session:
        row = await session.get(Room, room_id)
        if row is None:
            await _reply(client, room, event, "Room not found.")
            return
        target: Agent | None = None
        if agent_token is not None:
            target = await _room_agent_by_name_or_alias(
                client, session, room_id, agent_token
            )
            if target is None:
                await _reply(
                    client,
                    room,
                    event,
                    f"No agent named `{agent_token}` in this room. Run `!list-agents`.",
                )
                return
        decision = await _room_decision(
            host, session, room_id, event, "configure", command
        )
        if await _refused(client, room, event, decision):
            return
        if target is not None and not await _takes_instructions_from(
            host, session, target, room_id, event.user_id
        ):
            await _reply(
                client,
                room,
                event,
                f"You can't send every message to **{_label(target)}**: it "
                "doesn't take instructions from you, so it couldn't act on this "
                "room's messages for you. Nothing was changed.",
            )
            return
        before = await client._room_store.routing_choice(session, room_id)
        try:
            await set_room_routing(
                session, availability, client._room_store, row, mode, target
            )
        except AutoRouteRefused as refused:
            await _reply(client, room, event, f"{refused} Nothing was changed.")
            return
        await session.commit()
        await session.refresh(row)
        changed = await client._room_store.routing_choice(session, room_id) != before
        state = await room_routing_state(session, availability, row)
    if changed:
        await _reply_room_changed(
            client, room, event, _routing_reply(state, changed=True)
        )
    else:
        await _reply(client, room, event, _routing_reply(state, changed=False))


async def _takes_instructions_from(
    host: CommandConsumer,
    session: AsyncSession,
    agent: Agent,
    room_id: str,
    sender: str,
) -> bool:
    """Whether `agent` acts on `sender`'s messages here, as it must to be sent
    every message in the room for them."""
    resolver = AddressingResolver(
        room_store=host._room_store,
        room_role_store=host._room_role_store,
        client_store=host.client_store,
        agent_store=host._agent_store,
        external_user_store=host._external_user_store,
        live_connection_ids=host._connections.live_connection_ids,
    )
    decision = await resolver.permitted(
        session, agent=agent, room_id=room_id, sender=sender
    )
    return decision.allowed


async def _cmd_routing(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    words = event.args.split()
    if not words:
        await _show_routing(client, room, event, meta.room_id)
        return
    word = words[0].lower()
    if word not in _ROUTING_WORDS:
        await _reply(client, room, event, _ROUTING_USAGE)
        return
    mode = _ROUTING_WORDS[word]
    agent_tokens = _mention_tokens(" ".join(words[1:])) or [
        token.removeprefix("@") for token in words[1:]
    ]
    if mode is RoutingMode.ONE_AGENT:
        if len(agent_tokens) != 1:
            await _reply(
                client,
                room,
                event,
                "Name the agent to send every message to: `!routing one-agent @agent`.",
            )
            return
        agent_token: str | None = agent_tokens[0]
    elif len(words) > 1:
        await _reply(client, room, event, _ROUTING_USAGE)
        return
    else:
        agent_token = None
    await _set_routing(
        client, room, event, meta.room_id, mode, agent_token, command="routing"
    )


async def _cmd_follow_ups(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """`!follow-ups on|off`: Follow-ups or Mentions only."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    choice = event.args.strip().lower()
    if choice not in ("", "on", "off"):
        await _reply(
            client,
            room,
            event,
            "Usage: `!follow-ups on` (routing Follow-ups), `!follow-ups off` "
            "(routing Mentions only), or `!follow-ups` to see the room's routing.",
        )
        return
    if not choice:
        await _show_routing(client, room, event, meta.room_id)
        return
    await _set_routing(
        client,
        room,
        event,
        meta.room_id,
        RoutingMode.FOLLOW_UPS if choice == "on" else RoutingMode.MENTIONS_ONLY,
        None,
        command="follow-ups",
    )


_AUTO_ROUTE_USAGE = (
    "Usage: `!auto-route on` (routing Auto-route), `!auto-route off` (routing "
    "Follow-ups), `!auto-route` to see the room's routing, or "
    "`!auto-route fallback @agent` / `!auto-route fallback off` to name or "
    "clear the room's triage agent."
)


async def _cmd_auto_route(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """`!auto-route on|off`: Auto-route or Follow-ups. `!auto-route fallback`
    names the room's triage agent."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    words = event.args.split()
    choice = words[0].lower() if words else ""
    if choice == "fallback":
        await _auto_route_fallback(client, room, event, meta.room_id, words[1:])
        return
    if choice not in ("", "on", "off") or len(words) > 1:
        await _reply(client, room, event, _AUTO_ROUTE_USAGE)
        return
    if not choice:
        await _show_routing(client, room, event, meta.room_id)
        return
    await _set_routing(
        client,
        room,
        event,
        meta.room_id,
        RoutingMode.AUTO_ROUTE if choice == "on" else RoutingMode.FOLLOW_UPS,
        None,
        command="auto-route",
    )


async def _auto_route_fallback(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    room_id: str,
    args: list[str],
) -> None:
    """`!auto-route fallback [@agent|off]`: show, name or clear the room's
    triage agent, which gets what auto-route could not decide because the
    decision service failed."""
    async with client.session_factory() as session:
        row = await session.get(Room, room_id)
        if row is None:
            await _reply(client, room, event, "Room not found.")
            return
        if not args:
            current = auto_route_fallback_in(row.metadata_)
            agent = (
                await client._agent_store.get(session, current)
                if current is not None
                else None
            )
            await _reply(
                client,
                room,
                event,
                f"While the decision service is failing, messages auto-route "
                f"could not decide go to **{_label(agent)}**. Clear it with "
                "`!auto-route fallback off`."
                if current is not None
                else "This room has no triage agent: while the decision service "
                "is failing, messages auto-route could not decide go to nobody. "
                "Name one with `!auto-route fallback @agent`.",
            )
            return
        if len(args) > 1:
            await _reply(client, room, event, _AUTO_ROUTE_USAGE)
            return
        decision = await _room_decision(
            cast("CommandConsumer", client),
            session,
            room_id,
            event,
            "configure",
            "auto-route fallback",
        )
        if await _refused(client, room, event, decision):
            return
        handle = args[0]
        target: Agent | None = None
        if handle.lower() != "off":
            target = await room_agent(session, room_id, handle)
            if target is None:
                await _reply(
                    client,
                    room,
                    event,
                    f"No agent named `{handle.removeprefix('@')}` in this room. "
                    "Run `!list-agents`.",
                )
                return
        before = auto_route_fallback_in(row.metadata_)
        if before == (target.id if target is not None else None):
            await _reply(
                client,
                room,
                event,
                f"**{_label(target)}** is this room's triage agent already."
                if target is not None
                else "This room has no triage agent already.",
            )
            return
        try:
            await set_auto_route_fallback(session, client._room_store, row, target)
        except AutoRouteRefused as refused:
            await _reply(client, room, event, f"{refused} Nothing was changed.")
            return
        await session.commit()

    await _reply_room_changed(
        client,
        room,
        event,
        f"**{_label(target)}** is now this room's triage agent: while the "
        "decision service is failing, messages auto-route could not decide go "
        "to it, marked as a fallback."
        if target is not None
        else "This room no longer has a triage agent: while the decision "
        "service is failing, messages auto-route could not decide go to nobody.",
    )


async def _cmd_assign_agent(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """`!assign-agent @agent`: One agent."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    tokens = _mention_tokens(event.args)
    if not tokens:
        await _show_routing(client, room, event, meta.room_id)
        return
    await _set_routing(
        client,
        room,
        event,
        meta.room_id,
        RoutingMode.ONE_AGENT,
        tokens[0],
        command="assign-agent",
    )


async def _cmd_unassign_agent(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """`!unassign-agent`: a One agent room back to the workspace default."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    async with client.session_factory() as session:
        own = await client._room_store.routing_choice(session, meta.room_id)
    if own is None or own.mode is not RoutingMode.ONE_AGENT:
        await _reply(
            client,
            room,
            event,
            "No agent is assigned in this room. See its routing with `!routing`.",
        )
        return
    await _set_routing(
        client, room, event, meta.room_id, None, None, command="unassign-agent"
    )


def _label(agent: Agent | None) -> str:
    # No leading `@`: these notices are posted to the room, and a live mention
    # would address the agent.
    if agent is None:
        return "an agent that no longer exists"
    return agent_label_with_identifier(agent.display_name, agent.name)


async def _room_agent_by_name_or_alias(
    client: AgentRecipient, session: AsyncSession, room_id: str, token: str
) -> Agent | None:
    """The room member `token` names, by its name or its alias in this room."""
    for agent_id in await client._room_store.get_agent_ids(session, room_id):
        agent = await client._agent_store.get(session, agent_id)
        if agent is not None and agent.name.lower() == token.lower():
            return agent
    alias_target = await client._room_store.get_agent_id_by_alias(
        session, room_id, token
    )
    if alias_target is None:
        return None
    return await client._agent_store.get(session, alias_target)


async def _cmd_list_aliases(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        aliases = await client._room_store.list_aliases(session, meta.room_id)
        if not aliases:
            await _reply(client, room, event, "No aliases defined in this room.")
            return
        lines = ["**Aliases in this room:**"]
        for agent_id, alias in aliases.items():
            agent = await client._agent_store.get(session, agent_id)
            label = (
                agent_label_with_identifier(agent.display_name, agent.name)
                if agent
                else agent_id
            )
            # Render the alias WITHOUT a leading `@`: this text is posted as a
            # room message, and a live `@<alias>` would be re-parsed as a mention
            # and address the aliased agent.
            lines.append(f"- `{alias}` → **{label}**")

    await _reply(client, room, event, "\n".join(lines))


async def _cmd_set_alias(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    tokens = _mention_tokens(event.args)
    if len(tokens) < 2:
        await _reply(
            client,
            room,
            event,
            "Usage: `!set-alias @agent-name @alias` — the agent first, then the "
            "alias to give it in this room.",
        )
        return
    agent_token, alias = tokens[0], tokens[1]

    async with client.session_factory() as session:
        agent_ids = await client._room_store.get_agent_ids(session, meta.room_id)
        agents: list[Agent] = []
        for aid in agent_ids:
            agent = await client._agent_store.get(session, aid)
            if agent is not None:
                agents.append(agent)
        target = next(
            (a for a in agents if a.name.lower() == agent_token.lower()), None
        )
        if target is None:
            await _reply(
                client,
                room,
                event,
                f"No agent named `{agent_token}` in this room. Run `!list-agents`.",
            )
            return
        decision = await _room_decision(
            cast("CommandConsumer", client),
            session,
            meta.room_id,
            event,
            "set_alias",
            "set-alias",
            target=target,
        )
        if await _refused(client, room, event, decision):
            return
        try:
            validate_alias_format(alias)
            roles = await client._room_role_store.list_roles(session, meta.room_id)
            aliases_by_agent = await client._room_store.list_aliases(
                session, meta.room_id
            )
            check_alias_collisions(
                alias,
                target_agent_id=target.id,
                agent_names=[a.name for a in agents],
                role_names=[r.name for r in roles],
                aliases_by_agent=aliases_by_agent,
            )
        except AliasError as exc:
            await _reply(client, room, event, f"⚠️ {exc}")
            return
        label = agent_label_with_identifier(target.display_name, target.name)
        # No leading `@` on the alias: this reply is posted to the room, and a
        # live `@<alias>` would be re-parsed as a mention addressing the agent.
        if aliases_by_agent.get(target.id) == alias:
            await _reply(
                client,
                room,
                event,
                f"**{label}** goes by `{alias}` in this room already.",
            )
            return
        await client._room_store.set_alias(session, meta.room_id, target.id, alias)
        await session.commit()

    await _reply_room_changed(
        client,
        room,
        event,
        f"Alias set — address **{label}** as `{alias}` in this room.",
    )


async def _cmd_remove_alias(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    tokens = _mention_tokens(event.args)
    if not tokens:
        await _reply(
            client,
            room,
            event,
            "Usage: `!remove-alias @alias` (or `@agent-name`).",
        )
        return
    token = tokens[0]

    async with client.session_factory() as session:
        target_id = await client._room_store.get_agent_id_by_alias(
            session, meta.room_id, token
        )
        if target_id is None:
            # Fall back to treating the token as the agent's real name.
            agent = await client._agent_store.get_by_name(session, token)
            if agent is not None:
                room_agent_ids = await client._room_store.get_agent_ids(
                    session, meta.room_id
                )
                has_alias = await client._room_store.get_alias(
                    session, meta.room_id, agent.id
                )
                if agent.id in room_agent_ids and has_alias:
                    target_id = agent.id
        if target_id is None:
            await _reply(
                client,
                room,
                event,
                f"No alias `{token}` in this room. Run `!list-aliases`.",
            )
            return
        aliased = await client._agent_store.get(session, target_id)
        decision = await _room_decision(
            cast("CommandConsumer", client),
            session,
            meta.room_id,
            event,
            "set_alias",
            "remove-alias",
            target=aliased,
        )
        if await _refused(client, room, event, decision):
            return
        await client._room_store.set_alias(session, meta.room_id, target_id, None)
        await session.commit()

    await _reply_room_changed(client, room, event, f"Removed the `{token}` alias.")


# ── An agent's settings in this room ──────────────────────────────────────────

AGENT_SETTINGS_COMMAND = "agent-settings"

AGENT_SETTINGS_USAGE = (
    f"Usage: `!{AGENT_SETTINGS_COMMAND} @agent` to see what an agent runs with "
    f"in this room, `!{AGENT_SETTINGS_COMMAND} @agent provider <provider>`, "
    f"`… model <model>`, `… effort <effort>` or `… instructions <text>` to change "
    f"it for this room alone, and `!{AGENT_SETTINGS_COMMAND} @agent reset` to "
    "have it run here as it does everywhere."
)

# What `!agent-settings` sets, and how each is written into a room's settings.
_AGENT_SETTINGS_WORDS: dict[str, Callable[[str], dict[str, Any]]] = {
    "provider": lambda value: {"provider": value},
    "model": lambda value: {"model": value},
    "effort": lambda value: {"advanced_config": {"effort": value}},
    "instructions": lambda value: {"instructions": value},
}


async def _cmd_agent_settings(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    """See or change what an agent runs with in this room alone: its provider,
    model, effort and instructions added to its own (`management/room_settings.py`).
    Anyone in the room may see them; changing them is for the room's owner or
    a room admin, or the agent's own owner."""
    host = cast("CommandConsumer", client)
    parts = (event.args or "").split(None, 2)
    meta = await host._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(host, room, event, "Room not found.")
        return
    if not parts:
        await _reply(host, room, event, AGENT_SETTINGS_USAGE)
        return
    token = _bare_name(parts[0]).replace("`", "'")
    word = parts[1].lower() if len(parts) > 1 else ""
    value = parts[2].strip() if len(parts) > 2 else ""
    if word and word != "reset" and (word not in _AGENT_SETTINGS_WORDS or not value):
        await _reply(host, room, event, AGENT_SETTINGS_USAGE)
        return

    core = host._agent_admin.core
    port = core.management_port() if core.management_port is not None else None
    tenant_id = require_tenant_id()
    async with host.session_factory() as session:
        target = await _room_agent_by_name_or_alias(
            client, session, meta.room_id, token
        )
        if target is None:
            await _reply(
                host,
                room,
                event,
                f"No agent named `{token}` in this room. Run `!list-agents`.",
            )
            return
        label = _label(target)
        if not word:
            current = await core.room_store.get_agent_settings(
                session, meta.room_id, target.id
            )
            await _reply(
                host,
                room,
                event,
                f"**{label}** in this room:\n"
                + "".join(f"- {line}\n" for line in room_settings_lines(current)),
            )
            return
        decision = await _room_decision(
            host,
            session,
            meta.room_id,
            event,
            "agent_settings",
            AGENT_SETTINGS_COMMAND,
            target=target,
        )
        if await _refused(client, room, event, decision):
            return
        is_managed = (
            port is not None
            and await AgentDefinitionStore().get_for_agent(
                session, tenant_id, target.id
            )
            is not None
        )
        if not is_managed:
            raw_models = await core.agent_store.get_models(session, target.id)
            if not raw_models:
                await _reply(
                    host,
                    room,
                    event,
                    "⚠️ Nothing was changed: this agent is not managed by Switch "
                    "and advertises no selectable models, so it has no settings "
                    "Switch can change for one room.",
                )
                return
            default_provider = agent_default_provider(target)
            catalog = [
                model_summary(m, default_provider=default_provider) for m in raw_models
            ]
            if word == "reset":
                stored: dict[str, Any] | None = None
            else:
                current = await core.room_store.get_agent_settings(
                    session, meta.room_id, target.id
                )
                try:
                    asked = RoomAgentSettings.model_validate(
                        _AGENT_SETTINGS_WORDS[word](value)
                    )
                    merged = merged_direct_settings(current, asked, catalog)
                    merged.check_for_direct_models(catalog)
                except ValidationError as exc:
                    first = exc.errors()[0]
                    msg = str(first.get("msg", exc)).removeprefix("Value error, ")
                    await _reply(host, room, event, f"⚠️ Nothing was changed: {msg}.")
                    return
                except ValueError as exc:
                    await _reply(host, room, event, f"⚠️ Nothing was changed: {exc}.")
                    return
                stored = merged.stored()
            await core.room_store.set_agent_settings(
                session, meta.room_id, target.id, stored
            )
            await session.commit()
            await _reply_room_changed(
                client,
                room,
                event,
                f"**{label}** in this room:\n"
                + "\n".join(f"- {line}" for line in room_settings_lines(stored)),
            )
            return
    assert port is not None
    try:
        if word == "reset":
            settings = None
        else:
            settings = await port.changed_room_settings(
                tenant_id,
                target.id,
                meta.room_id,
                _AGENT_SETTINGS_WORDS[word](value),
            )
        stored = await port.set_room_settings(
            tenant_id, target.id, meta.room_id, settings
        )
    except AgentManagementRefused as exc:
        await _reply(host, room, event, f"⚠️ {exc}")
        return
    await _reply_room_changed(
        client,
        room,
        event,
        f"**{label}** in this room:\n"
        + "\n".join(f"- {line}" for line in room_settings_lines(stored)),
    )


# ── Room admins ───────────────────────────────────────────────────────────────


async def _cmd_add_room_admin(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """Make someone in the room a room admin: the room's owner
    (`room_admins`)."""
    await _change_room_admins(client, room, event, add=True)


async def _cmd_remove_room_admin(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """Take someone off the room's room admins: the room's owner, or a room
    admin stepping down."""
    await _change_room_admins(client, room, event, add=False)


async def _change_room_admins(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, *, add: bool
) -> None:
    command = "add-room-admin" if add else "remove-room-admin"
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    names = [token.lstrip("@") for token in _mention_tokens(event.args)]
    if len(names) != 1:
        await _reply(
            client,
            room,
            event,
            f"Usage: `!{command} @person` — one person in this room, by their "
            "name here.",
        )
        return
    name = names[0]
    host = cast("CommandConsumer", client)
    async with tenant_session(host.session_factory, host.tenant_id) as session:
        row = await session.get(Room, meta.room_id)
        if row is None:
            await _reply(client, room, event, "Room not found.")
            return
        try:
            user_id = await room_admins.find_person(
                session, host._room_store, row, name
            )
        except room_admins.RoomAdminRefused as refused:
            await _reply(client, room, event, f"{refused} Nothing was changed.")
            return
        sender = await _command_resolver(host).resolve_sender(session, event.user_id)
        acting = _acting_user_ids(sender)
        # A room admin may always step down, unless an agent posts for them.
        stepping_down = (
            not add
            and sender is not None
            and sender.kind == "user"
            and user_id in acting
        )
        if not stepping_down:
            decision = await _room_decision(
                host, session, meta.room_id, event, "manage_admins", command
            )
            if await _refused(client, room, event, decision):
                return
        by = user_id if stepping_down else (acting[0] if acting else None)
        try:
            if add:
                changed = await room_admins.add(
                    session,
                    host._room_store,
                    row,
                    user_id,
                    by=by,
                    chat_account=event.user_id,
                )
            else:
                changed = await room_admins.remove(
                    session,
                    host._room_store,
                    row,
                    user_id,
                    by=by,
                    chat_account=event.user_id,
                )
        except room_admins.RoomAdminRefused as refused:
            await _reply(client, room, event, f"{refused} Nothing was changed.")
            return
        await session.commit()

    if add:
        text = (
            f"**{name}** is now a room admin: they can change this room as its "
            "owner does, apart from deleting it, changing who can see it, and "
            "choosing room admins."
            if changed
            else f"**{name}** is a room admin already."
        )
    else:
        text = (
            f"**{name}** is no longer a room admin."
            if changed
            else f"**{name}** isn't a room admin."
        )
    if changed:
        await _reply_room_changed(client, room, event, text)
    else:
        await _reply(client, room, event, text)


async def _cmd_list_room_admins(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """Who owns the room, and who its room admins are."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    host = cast("CommandConsumer", client)
    async with tenant_session(host.session_factory, host.tenant_id) as session:
        row = await session.get(Room, meta.room_id)
        if row is None:
            await _reply(client, room, event, "Room not found.")
            return
        admins = await room_admins.list_admins(session, host._room_store, row.id)
        names = await UserStore().names_by_id(
            session, {a.user_id for a in admins} | {row.owner_id or ""}
        )
    owner = names.get(row.owner_id or "")
    lines = [
        f"**Owner:** {owner}"
        if owner
        else "**Owner:** nobody (only the server's operator can change this room)"
    ]
    if admins:
        lines.append("**Room admins:**")
        lines.extend(f"- {names.get(a.user_id, 'someone')}" for a in admins)
    else:
        lines.append(
            "No room admins. The room's owner can add one with `!add-room-admin`."
        )
    await _reply(client, room, event, "\n".join(lines))


async def _cmd_invite(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    tokens = _mention_tokens(event.args)
    if not tokens:
        await _reply(
            client,
            room,
            event,
            "Usage: `!invite-agent @agent-name` — the agent to add to this room.",
        )
        return
    token = tokens[0]

    async with client.session_factory() as session:
        # Resolve registry-wide (not room-scoped): the agent is being invited, so
        # by definition it is not in the room yet. Case-insensitive, matching how
        # `@name` mentions are routed.
        target = await client._agent_store.get_by_name_insensitive(session, token)
        if target is None:
            await _reply(
                client,
                room,
                event,
                f"No agent named `{token}`. Run `!list-switch-agents` to see "
                "registered agents.",
            )
            return
        room_agent_ids = await client._room_store.get_agent_ids(session, meta.room_id)
        if target.id in room_agent_ids:
            await _reply(
                client,
                room,
                event,
                f"**{agent_label_with_identifier(target.display_name, target.name)}** is already in this room.",
            )
            return
        refusal = await chat_invite_refusal(
            _command_resolver(cast("CommandConsumer", client)),
            session,
            target=target,
            room_id=meta.room_id,
            sender=event.user_id,
            markdown=True,
        )
        if refusal is not None:
            await _reply(client, room, event, refusal)
            return

    label = agent_label_with_identifier(target.display_name, target.name)

    async def say_added() -> None:
        await _reply_room_changed(
            client, room, event, f"Added **{label}** to this room."
        )

    # `invite-agent` is admin-owned, so only the always-present admin client
    # runs this handler — the `room_service` reference lives on CommandConsumer.
    # Reuse `add_agents_to_room` (the same path as the `invite_agent_to_room`
    # MCP tool) so the agent is invited to the room AND added to any bridged
    # channel. "Added" is said once the agent is recorded and before it joins,
    # so it reads ahead of the agent's greeting.
    added = await cast("CommandConsumer", client)._room_service.add_agents_to_room(
        meta.room_id, agent_names=[target.name], once_recorded=say_added
    )
    if not added:
        await _reply(client, room, event, f"**{label}** is already in this room.")


async def _cmd_remove_agent(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    tokens = _mention_tokens(event.args)
    if not tokens:
        await _reply(
            client,
            room,
            event,
            "Usage: `!remove-agent @agent-name` — the agent to remove from this room.",
        )
        return
    token = tokens[0]

    # `remove-agent` is admin-owned, so only the always-present admin client
    # runs this handler.
    host = cast("CommandConsumer", client)
    async with tenant_session(host.session_factory, host.tenant_id) as session:
        target = await _room_agent_by_name_or_alias(
            client, session, meta.room_id, token
        )
        if target is None:
            await _reply(
                client,
                room,
                event,
                f"No agent named `{token}` in this room. Run `!list-agents`.",
            )
            return
        decision = await _room_decision(
            host,
            session,
            meta.room_id,
            event,
            "remove_member",
            "remove_agent",
            target=target,
        )
        if await _refused(client, room, event, decision):
            return

    removed = await host._room_service.remove_agents_from_room(
        meta.room_id, [target.id], removed_by=event.user_name or None
    )
    if removed:
        await _reply_room_changed(
            client, room, event, f"Removed **{_label(target)}** from this room."
        )
    else:
        await _reply(
            client, room, event, f"**{_label(target)}** had left this room already."
        )


async def _cmd_remove_user(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    """Take people out of the room and its channel: the room's owner or a
    room admin, as for removing anyone (`room_policy`). Never in a direct
    or group conversation, whose platform fixes who is in it."""
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    names = [token.lstrip("@") for token in _mention_tokens(event.args)]
    if not names:
        await _reply(
            client,
            room,
            event,
            "Usage: `!remove-user @username` — the person to remove from this "
            "room, by their name here.",
        )
        return

    # `remove-user` is admin-owned, so only the always-present admin client
    # runs this handler.
    host = cast("CommandConsumer", client)
    async with tenant_session(host.session_factory, host.tenant_id) as session:
        row = await session.get(Room, meta.room_id)
        if row is not None and row.channel_type in room_policy.FIXED_MEMBERSHIP:
            await _reply(
                client,
                room,
                event,
                "Nobody can be removed from this conversation through Switch: "
                "who is in it is up to the platform.",
            )
            return
        names_owner = row is not None and await names_the_owner(session, row, names)
        decision = await _room_decision(
            host,
            session,
            meta.room_id,
            event,
            "remove_owner" if names_owner else "remove_member",
            "remove_user",
        )
        if await _refused(client, room, event, decision):
            return

    try:
        misses = await host._room_service.remove_users_from_room(
            meta.room_id, names, removed_by=event.user_name or event.user_id
        )
    except ValueError as e:
        await _reply(client, room, event, f"Could not remove anyone: {e}")
        return
    not_in_room = [m.name for m in misses if m.reason == "not_in_room"]
    refused = [m.name for m in misses if m.reason == "platform_refused"]
    missed = {m.name for m in misses}
    removed = [name for name in names if name not in missed]
    lines: list[str] = []
    if removed:
        lines.append("Removed " + ", ".join(f"**{n}**" for n in removed) + ".")
    if refused:
        lines.append(
            "Could not remove "
            + ", ".join(f"**{n}**" for n in refused)
            + ": this channel would not let Switch take them out, so they stay "
            "in the room. Remove them from the channel itself, and Switch will "
            "follow."
        )
    if not_in_room:
        lines.append(
            "Nobody in this room goes by "
            + ", ".join(f"`{n}`" for n in not_in_room)
            + "."
        )
    if removed:
        await _reply_room_changed(client, room, event, "\n".join(lines))
    else:
        await _reply(client, room, event, "\n".join(lines))


def _command_resolver(host: CommandConsumer) -> AddressingResolver:
    """Who sent a command, for the Switch app's command consumer, which has
    no addressing resolver of its own (an agent's recipient does)."""
    return AddressingResolver(
        room_store=host._room_store,
        room_role_store=host._room_role_store,
        client_store=host.client_store,
        agent_store=host._agent_store,
        external_user_store=host._external_user_store,
        live_connection_ids=host._connections.live_connection_ids,
    )


async def _room_decision(
    host: CommandConsumer,
    session: AsyncSession,
    room_id: str,
    event: CommandEvent,
    action: RoomAction,
    command: str,
    *,
    target: Agent | None = None,
) -> RoomDecision:
    """The room policy's answer (`room_policy`) for a chat command's sender.

    They posted in the room, so they are in it, with or without a linked
    Switch account. They act as the Switch users who linked the chat account,
    the Console user who wrote it, whoever the platform posted it for, or an
    agent's owner. `target` is the agent the command acts on, if any: a
    person owning it may always; an agent whose owner owns it may only if it is
    that agent, takes requests from it, or the agent can manage agents, since its
    owner's "only me" was a choice. Being the operator is asked last, and
    recorded, only when nothing else lets them; administering the workspace
    is not asked at all.
    """
    row = await session.get(Room, room_id)
    if row is None:
        return RoomDecision(False, "Room not found.")
    sender = await _command_resolver(host).resolve_sender(session, event.user_id)
    user_ids = _acting_user_ids(sender)

    # An agent that takes requests from people other than its owner doesn't
    # get its owner's room-owner or admin rights: whoever may address it
    # could otherwise use them.
    owner_rights = True
    acting: Agent | None = None
    if sender is not None and sender.kind == "agent":
        acting = await host._agent_store.get(session, sender.id)
        owner_rights = acting is not None and not await others_can_address(
            session, acting
        )

    owns_as_agent = False
    if sender is not None and sender.kind == "agent" and target is not None:
        acting_owner = (
            await acting_owner_id(session, acting) if acting is not None else None
        )
        owns_as_agent = (
            acting is not None
            and acting_owner is not None
            and acting_owner == target.owner_id
            and (
                acting.id == target.id
                or acting.can_manage_agents
                or (
                    await _command_resolver(host).permitted(
                        session, agent=target, room_id=room_id, sender=event.user_id
                    )
                ).allowed
            )
        )

    def owns(principal: Principal) -> bool:
        if target is None or principal.id is None:
            return False
        if sender is not None and sender.kind == "agent":
            return owns_as_agent
        return principal.id == target.owner_id

    def decide(principal: Principal, *, room_admin: bool = False) -> RoomDecision:
        # Posted in the room's own conversation, so from inside it.
        return room_policy.decide(
            RoomCaller(
                principal,
                in_room=True,
                owner_rights=owner_rights,
                room_admin=room_admin,
            ),
            row,
            action,
            owns_target=owns(principal),
            from_inside=True,
        )

    for user_id in user_ids:
        decision = decide(Principal(user_id, is_admin=False, is_operator=False))
        if decision.allowed:
            return decision
        # Whether they are a room admin is asked only when it would let them.
        as_admin = decide(
            Principal(user_id, is_admin=False, is_operator=False), room_admin=True
        )
        if as_admin.allowed and await room_admins.is_room_admin(
            session, host._room_store, room_id, user_id
        ):
            return as_admin
    for user_id in user_ids if owner_rights else []:
        user = await session.get(User, user_id)
        if (
            user is not None
            and user.role == "admin"
            and await administers_on_record(
                session,
                host.session_factory,
                UserStore(),
                user,
                target_type="room",
                target_id=room_id,
                details={"event": "chat_command", "command": command},
            )
        ):
            return decide(Principal(user_id, is_admin=True, is_operator=True))
    decision = decide(
        Principal(user_ids[0] if user_ids else None, is_admin=False, is_operator=False)
    )
    if decision.allowed or user_ids or (sender is not None and sender.kind != "user"):
        return decision
    return RoomDecision(False, f"{decision.reason} {LINK_YOUR_ACCOUNT}")


def _acting_user_ids(sender: SenderPrincipal | None) -> list[str]:
    """The Switch users a command's sender acts as: the people who linked the
    chat account, the Console user who wrote it, an agent's owner, or whoever
    the platform posted it for."""
    if sender is None:
        return []
    if sender.kind == "user":
        return list(sender.user_ids)
    if sender.kind == "agent":
        return [sender.owner_user_id] if sender.owner_user_id else []
    return [sender.on_behalf_of] if sender.on_behalf_of else []


LINK_YOUR_ACCOUNT = (
    "Switch can't tell who you are until you link this chat account to your "
    "Switch account, in Switch Console."
)


async def _refused(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    decision: RoomDecision,
) -> bool:
    """Reply with the policy's reason and return True when it said no."""
    if decision.allowed:
        return False
    await _reply(client, room, event, f"{decision.reason} Nothing was changed.")
    return True


# ── Rename and delete ─────────────────────────────────────────────────────────


def _bare_name(token: str) -> str:
    return token.strip().lstrip("@")


@dataclass(frozen=True)
class _Authority:
    """Whether this command's sender may rename or delete an agent: the Switch
    user they act as when they may, or why not when they may not."""

    user_id: str | None
    refusal: str | None


async def _sender_account(
    host: CommandConsumer, session: AsyncSession, event: CommandEvent
) -> ExternalUser | None:
    """The chat account that sent this command, or None when it came from none.

    A message written in Console, or by the platform on someone's behalf, is
    no chat account's, so it proves nothing about one: only the platform
    saying who posted a message does.
    """
    client = await host.client_store.get_by_transport_user_id(session, event.user_id)
    if client is None:
        return None
    return await host._external_user_store.get_by_client_id(session, client.id)


async def _manage_authority(
    host: CommandConsumer,
    session: AsyncSession,
    event: CommandEvent,
    agent: Agent,
    *,
    deleting: bool,
) -> _Authority:
    """Whether this command's sender may rename `agent`, or delete it when
    `deleting`.

    The same rule as the gateway: renaming is the agent's owner's or the
    operator's; deleting is also a workspace admin's (`authz.can_oversee`).
    The sender is a person — from a chat account they linked, or signed in to
    Switch Console — resolved the same way `!agent-change` does.
    An unlinked chat account cannot be told apart from anyone else, so it is
    refused with what to do about it; an agent or system sender is always
    refused.
    """
    sender = await _command_resolver(host).resolve_sender(session, event.user_id)
    if sender is None or sender.kind != "user":
        return _Authority(
            None,
            "Only a person can rename or delete an agent, from their own chat "
            "account or Switch Console.",
        )
    if not sender.user_ids:
        return _Authority(
            None,
            "This chat account isn't linked to a Switch user, so I can't tell "
            "whether you own this agent. Link it to your Switch user in Switch "
            "Console (Messaging apps) and confirm it with the code shown there, "
            "then try again.",
        )
    check = can_oversee if deleting else can_manage
    for user_id in sender.user_ids:
        user = await host._user_store.get(session, user_id)
        if user is None:
            continue
        if owns(Principal(user.id, is_admin=False, is_operator=False), agent.owner_id):
            return _Authority(user.id, None)
        is_operator = user.role == "admin"
        if not deleting and not is_operator:
            continue
        is_admin = await administers_on_record(
            session,
            host.session_factory,
            host._user_store,
            user,
            target_type="agent",
            target_id=agent.id,
            details={"event": "chat_command", "command": "manage_agent"},
        )
        if check(
            Principal(user.id, is_admin=is_admin, is_operator=is_operator and is_admin),
            agent.owner_id,
        ):
            return _Authority(user.id, None)
    if deleting:
        return _Authority(
            None, "Only the agent's owner or a workspace admin can delete it."
        )
    return _Authority(None, "Only the agent's owner can rename it.")


async def _cmd_link_account(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    """Confirm a link to a Switch user with the code Console showed (CHOO-3881).

    The bridge that hears this answers it itself (`chat_account_links`), so it
    only reaches a room when someone types it there without a chat account:
    in Console, or as an agent. The same function answers either way.
    """
    host = cast("CommandConsumer", client)
    code = (event.args or "").strip()
    if not code:
        await _reply(host, room, event, LINK_USAGE)
        return

    # Replied after the session has closed: a rejected code may have locked
    # the request it was checked against.
    reply: str | None
    async with host.session_factory() as session:
        account = await _sender_account(host, session, event)
        if account is None:
            reply = (
                "⚠️ Only a chat account can confirm a link to itself, by posting "
                "the code from that account."
            )
        else:
            reply = await confirm_with_code(
                session,
                external_user_store=host._external_user_store,
                user_store=host._user_store,
                account=account,
                account_name=account.external_username,
                code=code,
                only_here=True,
                # An in-room command has no telemetry service to hand, so a
                # link confirmed this way goes unreported; the bridge's own
                # commands and prompts report theirs.
                telemetry=None,
            )
    if reply is not None:
        await _reply(host, room, event, reply)


async def _cmd_unlink_account(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    """Show which Switch users this chat account is linked to, or remove one.

    Answered by the bridge that hears it, like `link-account`; see there.
    """
    host = cast("CommandConsumer", client)
    reply: str | None
    async with host.session_factory() as session:
        account = await _sender_account(host, session, event)
        if account is None:
            reply = "⚠️ Only a chat account can unlink itself, from that account."
        else:
            reply = await unlink_account(
                session,
                external_user_store=host._external_user_store,
                user_store=host._user_store,
                room_service=host._room_service,
                account=account,
                wanted=event.args or "",
                only_here=True,
            )
    # After the session has closed, so no lock is held while the reply is
    # written.
    if reply is not None:
        await _reply(host, room, event, reply)


async def _cmd_rename_agent(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    host = cast("CommandConsumer", client)
    usage = (
        "Usage: `!rename-agent @agent new-name [Display Name]`. Leave out the "
        "display name to keep it, or to have it follow the new name when it is "
        "just the old name written out."
    )
    parts = (event.args or "").split(maxsplit=2)
    if len(parts) < 2:
        await _reply(host, room, event, usage)
        return
    old, new_name = _bare_name(parts[0]), _bare_name(parts[1])
    given_label = strip_quotes(parts[2]) if len(parts) == 3 else None

    async with host.session_factory() as session:
        agent = await host._agent_store.get_by_name_insensitive(session, old)
        if agent is None:
            await _reply(
                host,
                room,
                event,
                f"No agent named `{old}`. Run `!list-switch-agents` to see registered agents.",
            )
            return
        refusal = (
            await _manage_authority(host, session, event, agent, deleting=False)
        ).refusal
        agent_id, old_name, old_label = agent.id, agent.name, agent.display_name
        # Not held across the rename, which opens its own sessions and calls
        # every bridge.
        await session.commit()
    if refusal is not None:
        await _reply(host, room, event, f"⚠️ {refusal}")
        return

    display_name = (
        given_label
        if given_label is not None
        else label_after_rename(old_label, old_name, new_name)
    )
    try:
        result = await host._agent_admin.core.rename_agent(
            agent_id=agent_id, new_name=new_name, display_name=display_name
        )
    except (AgentExistsError, AgentRenameRefused, ValueError) as exc:
        await _reply(host, room, event, f"⚠️ Not renamed: {exc}")
        return

    label = agent_label_with_identifier(result.display_name, result.new_name)
    if result.old_name == result.new_name:
        lines = [f"Updated **{label}**."]
    else:
        lines = [
            f"Renamed `{result.old_name}` to **{label}**. Mention it by its new "
            "name from now on."
        ]
    if result.bridge_failures:
        lines.append(
            "Not yet updated on "
            + "; ".join(result.bridge_failures)
            + ". It catches up when that bridge next starts."
        )
    if result.templates_mentioning_old_name:
        lines.append(
            "Saved templates still naming the old name: "
            + ", ".join(f"`{name}`" for name in result.templates_mentioning_old_name)
            + "."
        )
    logger.info(
        "Renamed agent %s from %s to %s by in-room command from %s",
        agent_id,
        result.old_name,
        result.new_name,
        event.user_id,
    )
    await _reply(host, room, event, "\n".join(lines))


async def _cmd_delete_agent(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    host = cast("CommandConsumer", client)
    parts = (event.args or "").split()
    if not parts:
        await _reply(
            host,
            room,
            event,
            "Usage: `!delete-agent @agent`, then `!delete-agent @agent confirm` to go ahead.",
        )
        return
    name = _bare_name(parts[0])
    confirming = len(parts) > 1 and _bare_name(parts[1]).lower() == "confirm"

    async with host.session_factory() as session:
        agent = await host._agent_store.get_by_name_insensitive(session, name)
        if agent is None:
            await _reply(
                host,
                room,
                event,
                f"No agent named `{name}`. Run `!list-switch-agents` to see registered agents.",
            )
            return
        authority = await _manage_authority(host, session, event, agent, deleting=True)
        agent_id, agent_name = agent.id, agent.name
        label = agent_label_with_identifier(agent.display_name, agent.name)
        other_rooms = [
            r.transport_room_id
            for r in await host._room_store.get_rooms_for_agent(session, agent.id)
            if r.transport_room_id != room.room_id
        ]
        await session.commit()
    if authority.refusal is not None:
        await _reply(host, room, event, f"⚠️ {authority.refusal}")
        return

    meta = await host._resolve_room_meta(room.room_id)
    agent_request = (
        await host._agent_requests.take_async(meta.room_id, agent_id)
        if confirming and meta is not None
        else None
    )
    # Kept in Postgres under the Switch room, so the `confirm` can reach any
    # process; a room Switch has no record of keeps it in this one.
    if meta is not None:
        person_request = (
            confirming
            and await host._agent_requests.take_person_delete_async(
                meta.room_id, event.user_id, agent_id
            )
        )
    else:
        person_request = confirming and host.take_delete_request(
            room.room_id, event.user_id, agent_id
        )
    if not (agent_request or person_request):
        if meta is not None:
            await host._agent_requests.request_person_delete_async(
                meta.room_id, event.user_id, agent_id
            )
        else:
            host.request_delete(room.room_id, event.user_id, agent_id)
        await _reply(
            host,
            room,
            event,
            f"This permanently deletes **{label}**: its credentials, its place in "
            "every room, and its handle on connected chat platforms. To go ahead, "
            f"send `!delete-agent {agent_name} confirm` within 2 minutes.",
        )
        return

    try:
        deletion = await host._agent_admin.core.delete_agent(agent_id=agent_id)
    except ValueError as exc:
        await _reply(host, room, event, f"⚠️ Not deleted: {exc}")
        return
    async with host.session_factory() as session:
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=authority.user_id,
            action=AuditAction.AGENT_DELETED,
            target_type="agent",
            target_id=agent_id,
            details={
                "agent_name": agent_name,
                "via": "chat command",
                "requested_by_agent_name": (
                    agent_request.requested_by if agent_request else None
                ),
            },
        )
        await session.commit()
    asked = (
        f", as {agent_request.requested_by} asked" if agent_request is not None else ""
    )
    for other in other_rooms:
        try:
            await host.actor.send_admin(
                other,
                f"🗑️ **{label}** was deleted{asked}. It no longer answers here.",
                message_type=AdminMessageType.AGENT_LIFECYCLE,
                thread_root_id=None,
            )
        except Exception:
            logger.warning(
                "Could not announce the deletion of agent %s in %s",
                agent_id,
                other,
                exc_info=True,
            )
    lines = [f"Deleted **{label}**{asked}."]
    if deletion.bridge_failures:
        lines.append(
            "Clean-up still to finish on "
            + "; ".join(deletion.bridge_failures)
            + ". It finishes when that bridge next starts."
        )
    logger.info(
        "Deleted agent %s (%s) by in-room command from %s",
        agent_id,
        agent_name,
        event.user_id,
    )
    await _reply(host, room, event, "\n".join(lines))


AGENT_CHANGE_USAGE = (
    f"Usage: `!{CONFIRM_COMMAND} @agent` to see the change an agent asked to "
    f"make to it, then `!{CONFIRM_COMMAND} @agent confirm` to make it or "
    f"`!{CONFIRM_COMMAND} @agent drop` to drop it, or "
    f"`!{CONFIRM_COMMAND} @agent again` to reopen one that expired."
)

_CHANGE_MINUTES = int(CHANGE_CONFIRM_SECONDS // 60)


async def _owner_refusal(
    host: CommandConsumer,
    session: AsyncSession,
    event: CommandEvent,
    owner_id: str,
    doing: str,
) -> str | None:
    """Why this command's sender may not `doing` (confirm, reopen) a change
    to an agent of `owner_id`'s, or None when they are that owner, in person:
    from a chat account they linked, or in Switch Console. Never an agent,
    whoever owns it, and never a workspace admin acting for the owner."""
    sender = await _command_resolver(host).resolve_sender(session, event.user_id)
    if sender is not None and sender.kind == "user" and owner_id in sender.user_ids:
        return None
    if sender is not None and sender.kind == "user" and not sender.user_ids:
        return (
            f"Only the agent's owner can {doing} a change an agent asked for. "
            + LINK_YOUR_ACCOUNT
        )
    return (
        f"Only the agent's owner can {doing} a change an agent asked for, "
        "and only in person."
    )


async def _cmd_agent_change(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, _is_direct: bool
) -> None:
    """See, confirm or drop a change an agent asked to make to one of its
    owner's agents (`agent_change_requests`), or reopen one that expired.
    Anyone in the room may see it; only the owner may confirm, drop or
    reopen it. Confirming drops it instead while the owner, the agent that
    asked or the agent it changes is suspended; reopening refuses, and
    forgets it, once it no longer makes sense (`reopen_refusal`).

    A third argument is the request's nonce, which the notice's buttons
    send: a press drawn for an earlier request decides nothing. Every answer
    that moves the request on names the notice (`settled_extra`) so it can
    show the request's new state and buttons."""
    host = cast("CommandConsumer", client)
    parts = (event.args or "").split()
    if not parts:
        await _reply(host, room, event, AGENT_CHANGE_USAGE)
        return
    name = _bare_name(parts[0]).replace("`", "'")
    action = _bare_name(parts[1]).lower() if len(parts) > 1 else ""
    nonce = parts[2] if len(parts) > 2 else None
    meta = await host._resolve_room_meta(room.room_id)
    try:
        if action == "again":
            await _reopen_agent_change(host, room, event, meta, name, nonce)
        else:
            await _answer_agent_change(host, room, event, meta, name, action, nonce)
    except OutdatedChangeRequest:
        await _reply(
            host,
            room,
            event,
            "This request is from an older version of Switch and can't be "
            f"{'reopened' if action == 'again' else 'answered here'}; ask the "
            "agent again. Nothing was changed.",
        )


async def _answer_agent_change(
    host: CommandConsumer,
    room: RoomRef,
    event: CommandEvent,
    meta: RoomMeta | None,
    name: str,
    action: str,
    nonce: str | None,
) -> None:
    """Show, confirm or drop the change waiting for `name` in this room."""
    waiting = (
        await host._agent_requests.waiting_change_async(meta.room_id, name)
        if meta is not None
        else None
    )
    if waiting is None:
        await _reply(
            host,
            room,
            event,
            f"No change to `{name}` is waiting to be confirmed in this room. A "
            f"change an agent asks for expires after {_CHANGE_MINUTES} minutes; "
            f"its owner can reopen it with `!{CONFIRM_COMMAND} {name} again`.",
        )
        return
    if nonce is not None and nonce != waiting.nonce:
        await _reply(
            host,
            room,
            event,
            "That button is for an earlier request; nothing was changed.",
        )
        return
    lines = "".join(f"\n- {line}" for line in waiting.summary)
    if action not in ("confirm", "drop"):
        await _reply(
            host,
            room,
            event,
            f"{waiting.requested_by} asked for this, for `{waiting.agent_name}`:\n"
            f"{lines}\n\nIts owner can make it so with `{confirm_with(waiting.agent_name)}`"
            f", or drop it with `!{CONFIRM_COMMAND} {waiting.agent_name} drop`.",
        )
        return
    async with host.session_factory() as session:
        refusal = await _owner_refusal(
            host, session, event, waiting.owner_id, "confirm"
        )
        suspended = (
            await suspension_refusal(session, waiting)
            if refusal is None and action == "confirm"
            else None
        )
    if refusal is not None:
        await _reply(host, room, event, f"⚠️ {refusal} Nothing was changed.")
        return
    assert meta is not None
    # Only the request read above: one that replaced it meanwhile stays.
    request = await host._agent_requests.take_change_async(
        meta.room_id, name, nonce=waiting.nonce or None
    )
    if request is None or _without_notice(request) != _without_notice(waiting):
        await _reply(
            host,
            room,
            event,
            "That button is for an earlier request; nothing was changed."
            if nonce is not None
            else f"The change to `{name}` was already dealt with.",
        )
        return

    async def settle(body: str, state: str, result: str) -> None:
        assert request is not None
        await host.reply_command(
            room.room_id,
            body,
            thread_root_id=event.thread_id,
            extra_content=settled_extra(
                request,
                state=state,
                text=ended_text(request, result),
                brief=body,
                expires_at=None,
            ),
        )

    if suspended is not None:
        logger.warning(
            "Dropped the change %s asked for to %s at its confirmation: %s",
            request.requested_by,
            request.agent_name,
            suspended,
        )
        await settle(
            f"⚠️ {suspended}, so the change {request.requested_by} asked for "
            "was dropped. Nothing was changed.",
            "dropped",
            f"✖️ **Dropped** · {suspended}; nothing changed",
        )
        return
    if action == "drop":
        logger.info(
            "Owner dropped the change %s asked for to %s",
            request.requested_by,
            request.agent_name,
        )
        await settle(
            f"Dropped the change {request.requested_by} asked for. Nothing was "
            "changed.",
            "dropped",
            f"✖️ **Dropped by {event.user_name}** · nothing changed",
        )
        return
    try:
        if request.apply is not None:
            await request.apply()
        else:
            await apply_change_request(host._agent_admin.core, request)
    except ValueError as exc:
        # Management's refusals already say that nothing was changed.
        await settle(
            f"⚠️ {exc}",
            "failed",
            f"⚠️ **Approved by {event.user_name}** · it could not be made; "
            "nothing changed",
        )
        return
    await record_confirmed(
        host.session_factory, owner_id=request.owner_id, request=request
    )
    logger.info(
        "Owner confirmed the change %s asked for to %s",
        request.requested_by,
        request.agent_name,
    )
    done = (
        f"Created `{request.agent_name}`"
        if request.agent_id is None
        else f"Changed `{request.agent_name}`"
    )
    await settle(
        f"{done}, as {request.requested_by} asked:{lines}",
        "approved",
        made_result(request, event.user_name),
    )


async def _reopen_agent_change(
    host: CommandConsumer,
    room: RoomRef,
    event: CommandEvent,
    meta: RoomMeta | None,
    name: str,
    nonce: str | None,
) -> None:
    """`!agent-change <agent> again [nonce]`: put the change that expired
    back for another `CHANGE_CONFIRM_SECONDS`, as it was asked for, once its
    owner asks and it still makes sense."""
    requests = host._agent_requests
    lapsed = (
        await requests.lapsed_change_async(meta.room_id, name)
        if meta is not None
        else None
    )
    if lapsed is None or (nonce is not None and nonce != lapsed.nonce):
        current = lapsed or (
            await requests.waiting_change_async(meta.room_id, name)
            if meta is not None
            else None
        )
        if current is not None and nonce is not None and nonce != current.nonce:
            told = f"A newer request for `{name}` replaced this one."
        elif current is not None:
            told = f"The change to `{name}` is already waiting for its owner."
        else:
            told = (
                f"No expired change to `{name}` can be reopened in this room: "
                "it was already dealt with, or a new one was asked for."
                if nonce is None
                else "This request can no longer be reopened."
            )
        await _reply(host, room, event, f"{told} Nothing was changed.")
        return
    assert meta is not None
    async with host.session_factory() as session:
        refusal = await _owner_refusal(host, session, event, lapsed.owner_id, "reopen")
    if refusal is not None:
        await _reply(host, room, event, f"⚠️ {refusal} Nothing was changed.")
        return
    stale = await reopen_refusal(host._agent_admin.core, lapsed)
    if stale is not None:
        await requests.delete_change_async(meta.room_id, name, lapsed.nonce)
        logger.info(
            "Did not reopen the change %s asked for to %s: %s",
            lapsed.requested_by,
            lapsed.agent_name,
            stale,
        )
        told = (
            f"⚠️ The change {lapsed.requested_by} asked for was not reopened: "
            f"{stale}. Nothing was changed; ask the agent again if it is still "
            "wanted."
        )
        await host.reply_command(
            room.room_id,
            told,
            thread_root_id=event.thread_id,
            extra_content=settled_extra(
                lapsed,
                state="stale",
                text=ended_text(lapsed, f"✖️ **Not reopened** · {stale}"),
                brief=told,
                expires_at=None,
            ),
        )
        return
    reopened = await requests.reopen_change_async(meta.room_id, name, lapsed.nonce)
    if reopened is None:
        await _reply(
            host,
            room,
            event,
            f"The change to `{name}` was already dealt with. Nothing was changed.",
        )
        return
    logger.info(
        "Owner reopened the change %s asked for to %s",
        lapsed.requested_by,
        lapsed.agent_name,
    )
    await host.reply_command(
        room.room_id,
        f"Reopened the change {lapsed.requested_by} asked for to `{name}`. "
        + owner_can_reply(reopened.request, reopened.request.owner_name),
        thread_root_id=event.thread_id,
        extra_content=settled_extra(
            reopened.request,
            state="waiting",
            text=waiting_text(reopened.request, reopened.request.owner_name),
            brief=f"Reopened for {_CHANGE_MINUTES} minutes.",
            expires_at=reopened.expires_at,
        ),
    )


def _without_notice(request: ChangeRequest) -> dict[str, Any]:
    """The request as held, leaving out the notice recorded after holding it."""
    return {**request.to_payload(), "notice_event_id": None}


# Emoji + label shown per status by the !status command.
_STATUS_DISPLAY: dict[AgentStatus, tuple[str, str]] = {
    AgentStatus.LIVE: ("🟢", "live"),
    AgentStatus.NO_SESSION: ("⚪", "no session"),
    AgentStatus.DISCONNECTED: ("🔴", "disconnected"),
    AgentStatus.AWAITING_MANUAL_POLL: ("🟡", "awaiting manual poll"),
}

# Runtime-state label appended to the presence line when a live session is
# reporting what it is doing. "idle" is omitted — it carries no extra signal
# over the presence status.
_RUNTIME_STATE_DISPLAY: dict[str, str] = {
    "working": "⚙️ working",
    "awaiting-input": "✋ awaiting input",
}


def _format_status_lines(
    agents: list[Agent],
    statuses: dict[str, AgentStatus],
    runtime_states: dict[str, str],
) -> str:
    """Render the !status summary: one line per agent (sorted by the name it is
    shown under) with its presence emoji + label, runtime state (if any),
    and agent_type."""
    lines = ["**Agent status in this room:**"]
    for agent in sorted(agents, key=lambda a: (a.display_name or a.name).lower()):
        status = statuses.get(agent.id, AgentStatus.NO_SESSION)
        emoji, label = _STATUS_DISPLAY.get(status, ("", status.value))
        runtime = _RUNTIME_STATE_DISPLAY.get(runtime_states.get(agent.id, ""))
        name = agent_label_with_identifier(agent.display_name, agent.name)
        head = f"{emoji} **{name}** — {label}"
        if runtime is not None:
            head += f" · {runtime}"
        lines.append(f"- {head} · {agent.agent_type}")
    return "\n".join(lines)


async def _cmd_usage(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return
    async with tenant_session(client.session_factory, client.tenant_id) as session:
        report = await usage_report(
            session, client.agent.id, meta.room_id, datetime.now(UTC)
        )
    await _reply(client, room, event, report)


async def _cmd_status(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        agent_ids = await client._room_store.get_agent_ids(session, meta.room_id)
        agents = []
        for agent_id in agent_ids:
            agent = await client._agent_store.get(session, agent_id)
            if agent is not None:
                agents.append(agent)
        if not agents:
            await _reply(client, room, event, "No agents in this room.")
            return
        statuses = await compute_agent_statuses(
            session,
            agents,
            meta.room_id,
            client._agent_session_store,
            client._connections,
        )
        runtime_rows = await AgentRuntimeStateStore().get_by_room(session, meta.room_id)
        runtime_states = {row.agent_id: row.state for row in runtime_rows}

    await _reply(
        client,
        room,
        event,
        _format_status_lines(agents, statuses, runtime_states),
    )


async def _cmd_roles(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        roles = await client._room_role_store.list_roles(session, meta.room_id)
        if not roles:
            await _reply(client, room, event, "No roles defined in this room.")
            return
        holders = await client._room_role_store.live_holders_for_room(
            session, meta.room_id, client._connections.live_connection_ids()
        )
        holder_names: dict[str, str] = {}
        for holder_id in {h for ids in holders.values() for h in ids}:
            holder = await client._agent_store.get(session, holder_id)
            if holder is not None:
                holder_names[holder_id] = agent_label(holder.display_name, holder.name)

    lines = ["**Roles in this room:**"]
    for role in roles:
        kind = "exclusive" if role.exclusive else "shared"
        role_holders = holders.get(role.id, [])
        if role_holders:
            names = ", ".join(holder_names.get(h, h) for h in role_holders)
            status = f"🟢 held by {names}"
        else:
            status = "⚪ free"
        lines.append(f"- **{role.name}** _({kind})_ — {status}")
    await _reply(client, room, event, "\n".join(lines))


async def _package_sources(
    client: AgentRecipient,
    session: AsyncSession,
    room_id: str,
    kind: Literal["reference", "document"],
) -> dict[str, list[str]]:
    """Each item the room's packages bring, to the names of the packages that
    bring it. An agent in the room is sent every one of them, so they are
    listed whoever asks."""
    sources: dict[str, list[str]] = {}
    for pkg in await client._package_store.list_for_room(session, room_id):
        if kind == "reference":
            ids = await client._package_store.list_reference_ids_for_package(
                session, pkg.id
            )
        else:
            ids = await client._package_store.list_document_ids_for_package(
                session, pkg.id
            )
        for item_id in ids:
            sources.setdefault(item_id, []).append(pkg.name)
    return sources


def _via(package_names: list[str]) -> str:
    return "via " + ", ".join(package_names)


def _dashboard_url(frontend_base_url: str, tenant_id: str, path: str) -> str:
    """A link to `path` on the dashboard that names the room's workspace, so
    it opens there rather than in whichever workspace the reader's browser
    used last, where the room or resource is not found."""
    return f"{frontend_base_url}{path}?{urlencode({'workspace': tenant_id})}"


async def _cmd_list_documents(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        direct = await client._document_store.list_for_room(session, meta.room_id)
        sources = await _package_sources(client, session, meta.room_id, "document")
        direct_ids = {d.id for d in direct}
        fetched = await client._document_store.get_many(
            session, [i for i in sources if i not in direct_ids]
        )
        by_id = {d.id: d for d in fetched}
        docs = [*direct, *(by_id[i] for i in sources if i in by_id)]
        if not docs:
            await _reply(client, room, event, "No internal documents in this room.")
            return

        if client._frontend_base_url is None:
            logger.warning(
                "FRONTEND_BASE_URL is not configured; document listing will omit links"
            )

        lines = ["**Internal documents in this room:**"]
        for d in docs:
            scope = " _(room-scoped)_" if d.room_id is not None else ""
            via = f" _({_via(sources[d.id])})_" if d.id not in direct_ids else ""
            creator = ""
            if d.created_by_agent_id:
                agent = await client._agent_store.get(session, d.created_by_agent_id)
                if agent:
                    creator = (
                        f" — created by {agent_label(agent.display_name, agent.name)}"
                    )
            desc = f" — {d.description}" if d.description else ""
            if client._frontend_base_url is None:
                name_md = f"**{d.name}**"
            else:
                if d.room_id is not None:
                    url = _dashboard_url(
                        client._frontend_base_url,
                        client.tenant_id,
                        f"/rooms/{d.room_id}/documents/{d.id}",
                    )
                else:
                    url = _dashboard_url(
                        client._frontend_base_url,
                        client.tenant_id,
                        f"/resources/documents/{d.id}",
                    )
                name_md = f"[{d.name}]({url})"
            lines.append(f"- {name_md}{scope}{via}{desc}{creator}")

    await _reply(client, room, event, "\n".join(lines))


async def _cmd_list_references(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    async with client.session_factory() as session:
        direct = await client._reference_store.list_for_room(session, meta.room_id)
        sources = await _package_sources(client, session, meta.room_id, "reference")
        direct_ids = {r.id for r in direct}
        from_packages = []
        for ref_id in sources:
            if ref_id in direct_ids:
                continue
            ref = await client._reference_store.get(session, ref_id)
            if ref is not None:
                from_packages.append(ref)
    refs = [*direct, *from_packages]

    if not refs:
        await _reply(client, room, event, "No references in this room.")
        return

    if client._frontend_base_url is None:
        logger.warning(
            "FRONTEND_BASE_URL is not configured; reference listing will omit links"
        )

    lines = ["**References in this room:**"]
    for ref in refs:
        desc = f" — {ref.description}" if ref.description else ""
        if client._frontend_base_url is None:
            name_md = f"**{ref.name}**"
        else:
            url = _dashboard_url(
                client._frontend_base_url,
                client.tenant_id,
                f"/resources/references/{ref.id}",
            )
            name_md = f"[{ref.name}]({url})"
        kind = (
            ref.type if ref.id in direct_ids else f"{ref.type}, {_via(sources[ref.id])}"
        )
        lines.append(f"- {name_md} _({kind})_{desc}")

    await _reply(client, room, event, "\n".join(lines))


async def _cmd_room_url(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    meta = await client._resolve_room_meta(room.room_id)
    if meta is None:
        await _reply(client, room, event, "Room not found.")
        return

    if client._frontend_base_url is None:
        logger.warning(
            "FRONTEND_BASE_URL is not configured; cannot respond to room-url"
        )
        await _reply(
            client,
            room,
            event,
            "Frontend URL is not configured on this Switch instance.",
        )
        return

    url = _dashboard_url(
        client._frontend_base_url, client.tenant_id, f"/rooms/{meta.room_id}"
    )
    await _reply(client, room, event, f"Room URL: {url}")


async def _cmd_list_all_agents(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    _is_direct: bool,
) -> None:
    async with client.session_factory() as session:
        agents = await client._agent_store.get_all(session)

    if not agents:
        await _reply(client, room, event, "No agents registered.")
        return

    lines = ["**Available agents:**"]
    for agent in agents:
        desc = f" — {agent.description}" if agent.description else ""
        label = agent_label_with_identifier(agent.display_name, agent.name)
        lines.append(f"- **{label}**{desc}")
    await _reply(client, room, event, "\n".join(lines))


async def _cmd_agents_greet(
    client: AgentRecipient,
    room: RoomRef,
    event: CommandEvent,
    is_direct: bool,
) -> None:
    async with client.session_factory() as session:
        agent = await client._fresh_agent(session)
        reach = None if is_direct else await client.untagged_reach(session)
    if reach is None:
        label = agent_label(agent.display_name, agent.name)
        await _reply(client, room, event, f"Hi! I'm {label} — how can I help?")
    else:
        # `@{name}` here is a live mention handle the reader tags back, so it
        # stays the identifier whatever the agent is displayed as.
        await _reply(
            client,
            room,
            event,
            agent_greeting(agent.name, reach),
            extra_content={AGENT_GREETING_KEY: True},
        )


# ── Registry ──────────────────────────────────────────────────────────────────


COMMANDS: list[Command] = [
    Command(
        "help",
        "Show this list of commands.",
        _cmd_help,
        admin_owned=True,
    ),
    Command(
        "reset",
        "Reset a targeted agent's session (clears context, then reconnects). "
        "Usage: `!reset @agent-name` or `!reset @role` (the role's holder). "
        "A target is required — use `!reset-all-agents` to reset everyone.",
        _cmd_reset,
        decide=_decide_reset,
        args_spec=(
            CommandArg(
                "target",
                "Agent name, alias, or role to reset",
                required=True,
                names_agent=True,
            ),
        ),
        # The first @token names the agent to reset (by name or held role). A
        # bare `!reset` (no target) addresses NO ONE, so it can never
        # accidentally reset every agent — that is the explicit
        # `!reset-all-agents` command instead.
        addressed=_addressed_by_required_first_mention,
        admin_check=_check_control_target,
    ),
    Command(
        "reset-all-agents",
        "Reset EVERY agent's session in this room (clears context, then "
        "reconnects each). Usage: `!reset-all-agents`.",
        _cmd_reset,
        decide=_decide_reset,
        addressed=_addressed_everyone,
        managers_only=True,
    ),
    Command(
        "compact",
        "Compact a targeted agent's session context. "
        "Usage: `!compact @agent-name` or `!compact @role` (the role's holder). "
        "A target is required — use `!compact-all-agents` for everyone.",
        _cmd_compact,
        decide=_decide_compact,
        args_spec=(
            CommandArg(
                "target",
                "Agent name, alias, or role to compact",
                required=True,
                names_agent=True,
            ),
        ),
        # Require an explicit target — see `reset` — so a bare `!compact` never
        # fans out to the whole room by accident.
        addressed=_addressed_by_required_first_mention,
        admin_check=_check_control_target,
    ),
    Command(
        "compact-all-agents",
        "Compact EVERY agent's session context in this room. "
        "Usage: `!compact-all-agents`.",
        _cmd_compact,
        decide=_decide_compact,
        addressed=_addressed_everyone,
        managers_only=True,
    ),
    Command(
        "interrupt",
        "Interrupt a targeted agent's current turn. "
        "Usage: `!interrupt @agent-name` or `!interrupt @role` (the role's holder). "
        "A target is required — use `!interrupt-all-agents` for everyone.",
        _cmd_interrupt,
        decide=_decide_interrupt,
        args_spec=(
            CommandArg(
                "target",
                "Agent name, alias, or role to interrupt",
                required=True,
                names_agent=True,
            ),
        ),
        addressed=_addressed_by_required_first_mention,
        admin_check=_check_control_target,
    ),
    Command(
        "cancel",
        "Cancel a queued message before an agent starts working on it. "
        "Usage: `!cancel @agent-name [message-id]` or `!cancel @role`.",
        _cmd_cancel,
        decide=_decide_cancel,
        args_spec=(
            CommandArg("target", "Agent name, alias, or role to cancel", required=True),
            CommandArg(
                "message",
                "Optional message ID to cancel (defaults to latest queued message)",
                required=False,
            ),
        ),
        addressed=_addressed_by_required_first_mention,
        admin_check=_check_control_target,
    ),
    Command(
        "retry",
        "Run again the turn a message started, which ended without an answer. "
        "Sent by Switch Console's Retry: `!retry @agent-name <message id>`.",
        _cmd_retry,
        decide=_decide_retry,
        args_spec=(
            CommandArg("target", "Agent name, alias, or role to retry", required=True),
            CommandArg("message", "The id of the message to run again", required=True),
        ),
        addressed=_addressed_by_required_first_mention,
        hidden=True,
    ),
    Command(
        "interrupt-all-agents",
        "Interrupt EVERY agent's current turn in this room. "
        "Usage: `!interrupt-all-agents`.",
        _cmd_interrupt,
        decide=_decide_interrupt,
        addressed=_addressed_everyone,
        managers_only=True,
    ),
    Command(
        "list-agents",
        "List agents in this room.",
        _cmd_list_room_agents,
        admin_owned=True,
    ),
    Command(
        # Named `agents-status` rather than `status`: Slack reserves the
        # `/status` slash command, so it can't be registered.
        "agents-status",
        "Show each agent's presence status and capabilities in this room.",
        _cmd_status,
        admin_owned=True,
    ),
    Command(
        "usage",
        "Have an agent say how full its context is, when it last compacted "
        "and how its last turn went. Usage: `!usage @agent-name`, or "
        "`!usage` for every agent in the room.",
        _cmd_usage,
        args_spec=(
            CommandArg(
                "target",
                "Agent name, alias, or role to ask",
                required=False,
                names_agent=True,
            ),
        ),
    ),
    Command(
        "roles",
        "List this room's roles and who currently holds each.",
        _cmd_roles,
        admin_owned=True,
    ),
    Command(
        "list-documents",
        "List the room's internal documents.",
        _cmd_list_documents,
        admin_owned=True,
    ),
    Command(
        "list-references",
        "List the room's references.",
        _cmd_list_references,
        admin_owned=True,
    ),
    Command(
        "list-aliases",
        "List per-room agent aliases (`@alias` → agent).",
        _cmd_list_aliases,
        admin_owned=True,
    ),
    Command(
        "routing",
        "Choose how messages that tag nobody reach agents in this room: "
        "`auto` (Switch picks the agent with a decision service), `follow-ups` "
        "(a reply in an agent's thread, or the next message after its answer, "
        "reaches it), `mentions` (only messages that tag an agent), "
        "`one-agent @agent` (every message goes to that agent) or `default` "
        "(the workspace's default). Changing it is for the room's owner or a "
        "room admin. Usage: `!routing`, or `!routing auto|follow-ups|mentions|"
        "one-agent @agent|default`.",
        _cmd_routing,
        args_spec=(
            CommandArg(
                "mode",
                "auto, follow-ups, mentions, one-agent or default",
                required=False,
            ),
            CommandArg("agent", "The agent, for one-agent", required=False),
        ),
        admin_owned=True,
    ),
    Command(
        "follow-ups",
        "Set this room's routing to Follow-ups (`on`) or Mentions only (`off`). "
        "Changing it is for the room's owner or a room admin. Usage: `!follow-ups on`, "
        "`!follow-ups off`, or `!follow-ups`.",
        _cmd_follow_ups,
        args_spec=(CommandArg("state", "on or off", required=False),),
        admin_owned=True,
    ),
    Command(
        "auto-route",
        "Set this room's routing to Auto-route (`on`), where Switch picks the "
        "agent to answer messages that tag nobody with a decision service, or "
        "to Follow-ups (`off`). Usage: `!auto-route on`, `!auto-route off`, "
        "`!auto-route`, or `!auto-route fallback @agent|off` for the agent that "
        "gets them while the decision service is failing. Changing it is for "
        "the room's owner or a room admin.",
        _cmd_auto_route,
        args_spec=(
            CommandArg("state", "on, off, or fallback @agent|off", required=False),
        ),
        admin_owned=True,
    ),
    Command(
        "assign-agent",
        "Set this room's routing to One agent: every message goes to that "
        "agent unless it mentions someone else. Room owner or room admin only. "
        "Usage: `!assign-agent @agent-name`, "
        "or `!assign-agent` to see the room's routing.",
        _cmd_assign_agent,
        args_spec=(
            CommandArg(
                "agent", "The agent to assign", required=False, names_agent=True
            ),
        ),
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        "unassign-agent",
        "Return a One agent room to the workspace's default routing. Room owner "
        "or room admin only. Usage: `!unassign-agent`.",
        _cmd_unassign_agent,
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        "add-room-admin",
        "Make someone in this room a room admin, who can change it as its owner "
        "does: the room's owner. "
        "Usage: `!add-room-admin @person`.",
        _cmd_add_room_admin,
        args_spec=(
            CommandArg("person", "The person in this room to make one", required=True),
        ),
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        "remove-room-admin",
        "Take someone off this room's room admins: the room's owner, or a "
        "room admin stepping down. "
        "Usage: `!remove-room-admin @person`.",
        _cmd_remove_room_admin,
        args_spec=(CommandArg("person", "The room admin to take off", required=True),),
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        "list-room-admins",
        "Show who owns this room and who its room admins are. "
        "Usage: `!list-room-admins`.",
        _cmd_list_room_admins,
        admin_owned=True,
    ),
    Command(
        "set-alias",
        "Give an agent a room alias: the room's owner or a room admin, or the "
        "agent's own owner. Usage: `!set-alias @agent-name @alias`.",
        _cmd_set_alias,
        args_spec=(
            CommandArg(
                "agent",
                "The agent to give an alias to",
                required=True,
                names_agent=True,
            ),
            CommandArg("alias", "The alias to use for it in this room", required=True),
        ),
        admin_owned=True,
    ),
    Command(
        "remove-alias",
        "Remove a room alias: the room's owner or a room admin, or the agent's own "
        "owner. Usage: `!remove-alias @alias` (or `@agent-name`).",
        _cmd_remove_alias,
        args_spec=(
            CommandArg(
                "alias", "The alias to clear (or the agent's name)", required=True
            ),
        ),
        admin_owned=True,
    ),
    Command(
        AGENT_SETTINGS_COMMAND,
        "See or change what an agent runs with in this room alone (model, "
        "effort, extra instructions): the room's owner or a room admin, or the "
        f"agent's own owner. Usage: `!{AGENT_SETTINGS_COMMAND} @agent`, "
        f"`!{AGENT_SETTINGS_COMMAND} @agent model <model>` (or `effort <effort>`, "
        f"`instructions <text>`), `!{AGENT_SETTINGS_COMMAND} @agent reset`.",
        _cmd_agent_settings,
        args_spec=(
            CommandArg(
                "agent",
                "The agent whose settings in this room to see or change",
                required=True,
                names_agent=True,
            ),
            CommandArg(
                "setting",
                "model, effort, instructions or reset (leave empty to see them)",
                required=False,
            ),
            CommandArg(
                "value",
                "The model, effort or instructions to use in this room",
                required=False,
                free_text=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "invite-agent",
        "Add an existing agent to this room. Usage: `!invite-agent @agent-name`.",
        _cmd_invite,
        args_spec=(
            CommandArg(
                "agent",
                "The registered agent to add to this room",
                required=True,
                names_agent=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "remove-agent",
        "Remove an agent from this room: the room's owner or a room admin, or the "
        "agent's own owner. Usage: `!remove-agent @agent-name`.",
        _cmd_remove_agent,
        args_spec=(
            CommandArg(
                "agent",
                "The agent to remove from this room",
                required=True,
                names_agent=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "remove-user",
        "Remove a person from this room and its channel: the room's owner or "
        "a room admin. Usage: `!remove-user @username`.",
        _cmd_remove_user,
        args_spec=(
            CommandArg(
                "person", "The person to remove, by their name here", required=True
            ),
        ),
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        "link-account",
        "Confirm a link between this chat account and your Switch user, with "
        "the code Switch showed you. Usage: `!link-account CODE`.",
        _cmd_link_account,
        args_spec=(
            # Free text so a bridge passes it through as typed: a declared
            # name-style argument comes back with an `@` in front.
            CommandArg(
                "code",
                "The code Switch showed you",
                required=True,
                free_text=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "unlink-account",
        "Show which Switch users this chat account is linked to, or remove "
        "one. Usage: `!unlink-account`, or `!unlink-account NAME`.",
        _cmd_unlink_account,
        args_spec=(
            CommandArg(
                "user",
                "The Switch user to unlink (leave empty to list them)",
                required=False,
                free_text=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "rename-agent",
        "Rename an agent, and its display name with it. Its owner only. "
        "Usage: `!rename-agent @agent new-name [Display Name]`.",
        _cmd_rename_agent,
        args_spec=(
            CommandArg("agent", "The agent to rename", required=True, names_agent=True),
            CommandArg(
                "new_name", "Its new name (lowercase, no spaces)", required=True
            ),
            CommandArg(
                "display_name",
                "Its new display name (leave empty to keep it)",
                required=False,
                free_text=True,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "delete-agent",
        "Delete an agent everywhere, after a confirmation. Its owner or a "
        "workspace admin only. "
        "Usage: `!delete-agent @agent`, then `!delete-agent @agent confirm`.",
        _cmd_delete_agent,
        args_spec=(
            CommandArg("agent", "The agent to delete", required=True, names_agent=True),
            CommandArg("confirm", "Type confirm to go ahead", required=False),
        ),
        admin_owned=True,
        managers_only=True,
    ),
    Command(
        CONFIRM_COMMAND,
        "Confirm or drop a change an agent asked to make to one of your agents, "
        f"or reopen one that expired. Owner only. Usage: `!{CONFIRM_COMMAND} "
        f"@agent` to see it, then `!{CONFIRM_COMMAND} @agent confirm` or "
        f"`!{CONFIRM_COMMAND} @agent drop`; `!{CONFIRM_COMMAND} @agent again` "
        "reopens an expired one.",
        _cmd_agent_change,
        args_spec=(
            CommandArg(
                "agent",
                "The agent the change is for",
                required=True,
                names_agent=True,
            ),
            CommandArg(
                "action",
                "confirm, drop, or again (leave empty to see it)",
                required=False,
            ),
        ),
        admin_owned=True,
    ),
    Command(
        "room-url",
        "Show the frontend URL for this room.",
        _cmd_room_url,
        admin_owned=True,
    ),
    Command(
        "list-switch-agents",
        "List all agents registered on the Switch.",
        _cmd_list_all_agents,
        admin_owned=True,
    ),
    Command(
        "agents-greet",
        "Have agents in the room introduce themselves.",
        _cmd_agents_greet,
    ),
]

COMMANDS_BY_NAME: dict[str, Command] = {cmd.name: cmd for cmd in COMMANDS}


def commands_for(flags: Mapping[str, bool]) -> list[Command]:
    """The commands a server with these feature flags has, in `COMMANDS`
    order: every one that needs no flag, and each one whose flag is on."""
    return [cmd for cmd in COMMANDS if cmd.flag is None or flags.get(cmd.flag, False)]


def command_for(name: str, flags: Mapping[str, bool]) -> Command | None:
    """The command `name` on a server with these feature flags, or None when
    there is no such command or its flag is off there."""
    cmd = COMMANDS_BY_NAME.get(name)
    if cmd is None or (cmd.flag is not None and not flags.get(cmd.flag, False)):
        return None
    return cmd


async def dispatch_command(
    client: AgentRecipient, room: RoomRef, event: CommandEvent, is_direct: bool
) -> bool:
    """Runs a command.

    Returns True if the command was fully handled and should NOT be forwarded
    to the agent's event queue; False if it should also be enqueued.
    """
    cmd = COMMANDS_BY_NAME.get(event.command)
    if cmd is None:
        # The admin client is the room's command front-door and posts the
        # "unknown command" notice; agents stay silent.
        return True

    # Admin-owned commands are handled by the admin client; agents never run
    # them (on_command already filters, but guard here too).
    if cmd.admin_owned:
        return True

    if cmd.handler is not None:
        await cmd.handler(client, room, event, is_direct)

    return not cmd.forward_to_agent


async def dispatch_admin_command(
    host: CommandConsumer, room: RoomRef, event: CommandEvent
) -> None:
    """Run an admin-owned command on the admin client.

    The admin client is the room's single responder for room/info/alias
    commands, so it runs them unconditionally (no role/availability gating) and
    renders the result as an admin/system message. Commands that exist but are
    agent-owned are left to the agents; a name that matches no command gets an
    "unknown command" notice (the admin is the room's command front-door).
    A command whose feature flag is off here is unknown too."""
    cmd = command_for(event.command, host.feature_flags)
    if cmd is None:
        await _reply(host, room, event, f"Unknown command: `{event.command}`")
        return
    # Admin-side usage feedback (e.g. control commands with a bad/missing
    # target) runs even for agent-owned commands — the admin is the room's
    # front-door and gives the misuse notice the agents can't.
    if cmd.admin_check is not None:
        meta = await host._resolve_room_meta(room.room_id)
        if meta is not None:
            await cmd.admin_check(host, room, event, meta)
    if not cmd.admin_owned or cmd.handler is None:
        return
    is_direct = await host._is_direct_room(room.room_id)
    # Admin-owned handlers use only the store/reply surface both clients share
    # (never `.agent`), so the admin host satisfies the handler's contract.
    await cmd.handler(cast("AgentRecipient", host), room, event, is_direct)
