"""One agent in a room, as the router decides a room row for it.

The router (`delivery/router.py`) builds an `AgentRecipient` for every agent
member of a room each time a row is written to that room, and asks it two
things. While the row's transaction is open: is this row one of the agent's
own events, and what event does the agent receive for it (`decide_*`)? Once
the transaction has committed: what does the agent have left to say in the
room, that it cannot say itself (`Delivery.after`, `greet`,
`handle_command`)? That second part is the replies Switch posts on the
agent's behalf: a refusal when the sender may not address it, a notice when
it is offline, a greeting when it arrives, a command's answer.

The rules are the ones the agent's consumer used to apply when each room row
was delivered to it, moved here unchanged. What changed is when they run and
how often: once per row, on the process that wrote it, rather than once per
row on every process that ran a consumer for the agent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol
from urllib.parse import quote

from sqlalchemy import select

from switch_core.attachments import parse_attachment_group
from switch_core.authz import ORGANIZATION_ADMIN_TENANT_ROLE, TENANT_ADMIN_ROLES
from switch_core.bridges.agent.commands import (
    AGENT_GREETING_KEY,
    COMMANDS_BY_NAME,
    _addressed_by_name_or_role,
    _dashboard_url,
    agent_greeting,
    dispatch_command,
)
from switch_core.bridges.agent.protocol.message_events import (
    attachment_ref,
    message_event,
    removed_by,
    room_join_event,
    room_leave_event,
)
from switch_core.bridges.agent.protocol.presence import (
    agents_present_in,
    rooms_occupied,
)
from switch_core.bridges.agent.protocol.statuses import (
    agent_status_entry,
    host_failure_reason,
)
from switch_core.bridges.agent.protocol.types import (
    AgentEvent,
    CommandPayload,
    FollowUp,
)
from switch_core.budgets import BudgetExceeded, BudgetGuard
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    PLATFORM_MARKER,
    SAID_FOR_AGENT_FLAG,
    SENDER_IS_APP_MARKER,
    platform_on_behalf_of,
    platform_replies_in_channel,
)
from switch_core.clients.mentions import (
    mention_pattern as _mention_pattern,
)
from switch_core.clients.mentions import (
    mention_regex as _mention_regex,
)
from switch_core.clients.mentions import (
    mentionable_text as _mentionable_text,
)
from switch_core.clients.room_meta import RoomMeta
from switch_core.db.models import (
    Agent,
    AgentController,
    CloudMachine,
    MachineWorkspace,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.standing import organization_admin_of
from switch_core.db.stores.external_user_store import claimed_handle
from switch_core.db.stores.hosted_machine_store import admin_stopped, owner_stopped
from switch_core.delivery.addressing import (
    ADDRESSING_DENIED_MESSAGE,
    ADDRESSING_OWNER_ONLY_MESSAGE,
    ADDRESSING_UNCLAIMED_MESSAGE,
    AddressingDecision,
    AddressingResolver,
    IncomingMessage,
    ask_owner_to_let_in,
)
from switch_core.delivery.conversation import (
    ConversationRoute,
    UntaggedReach,
    untagged_reach,
)
from switch_core.events import (
    CommandEvent,
)
from switch_core.gateway.cloud_controllers import (
    agent_addressed,
    wake_controller_machine,
    wake_lifted_machine,
)
from switch_core.gateway.known_agents import known_agent_for
from switch_core.observability.catalogue import OBSERVER_FAILURES
from switch_core.observability.metrics import metrics
from switch_core.observability.throttle import WarningThrottle
from switch_core.providers.registry import provider_with_flags
from switch_core.telemetry.attribution import Attribution, current_attribution
from switch_core.transport import (
    InboundCustomEvent,
    InboundEvent,
    InboundMedia,
    InboundMembership,
    InboundMessage,
    RoomRef,
)
from switch_core.visibility.hosted_access import block_reason_in
from switch_core.visibility.reason_codes import StopReason
from switch_core.visibility.stop_reasons import room_line

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.announcer import Announcer
    from switch_core.bridges.agent.protocol.agent_connections import (
        AgentConnectionRegistry,
    )
    from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
    from switch_core.clients.actor import AgentActor
    from switch_core.db.models import Client
    from switch_core.db.stores.agent_session_store import AgentSessionStore
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.document_store import DocumentStore
    from switch_core.db.stores.external_user_store import ExternalUserStore
    from switch_core.db.stores.package_store import PackageStore
    from switch_core.db.stores.reference_store import ReferenceStore
    from switch_core.db.stores.room_role_store import RoomRoleStore
    from switch_core.db.stores.room_store import RoomStore
    from switch_core.decision.routing import ResolvedRouting
    from switch_core.delivery.conversation import ConversationDecision
    from switch_core.telemetry import TelemetryService
    from switch_core.telemetry.messages import MessageTelemetry

logger = logging.getLogger(__name__)

# One for the process rather than one per recipient: a recipient lives for one
# row, and a telemetry bug breaks the report for every agent.
_report_failures = WarningThrottle(60.0)


@dataclass(frozen=True)
class RoomMember:
    """An agent member of a room, as the router read it for one row.

    `alias` is the name the agent goes under in this room, if it has one, and
    `listening` whether it is set to receive `room_join` events here. Both come
    from the agent's `room_agents` row, read with the membership itself.
    `joined_at` is when the membership was written, on the database's clock.
    """

    agent: Agent
    client_id: str
    transport_user_id: str
    display_name: str
    alias: str | None
    listening: bool
    joined_at: datetime


class OwnEvent(NamedTuple):
    """One of an agent's own events, and the room row it comes from: its
    place in the room (`room_seq`) and the key the row is known by
    (`message_key`, the attachment group's id for a multi-file post)."""

    event: AgentEvent
    room_seq: int
    message_key: str | None


@dataclass(frozen=True)
class Delivery:
    """What was decided about one room row for one agent.

    `own_event` builds the agent's own event from the row once the row is
    written and has its place in the room, and is None when the row is not
    one of the agent's own events. `after` is what is left to do once the
    row has committed (a refusal or an offline notice to post, a report to
    make), and is None when there is nothing. Both take the row as written.

    `named` says whether a rule named the agent (its name, its alias here, a
    role it holds, a direct room), before its addressing policy and budget
    were applied: the router asks whether a message named anybody at all.

    `checks_membership` says that `after` asks whether the agent is still a
    member of the room itself, right before it would say or wake anything
    (`AgentRecipient.still_member`), so the router does not ask before running
    it. A message addressed to a connected agent leaves only a report to make,
    and asking first was a read for every agent a message was for.
    """

    own_event: Callable[[InboundEvent], OwnEvent] | None
    after: Callable[[InboundEvent], Awaitable[None]] | None
    named: bool = False
    checks_membership: bool = False


NOTHING = Delivery(own_event=None, after=None)


@dataclass(frozen=True)
class RecipientServices:
    """What every recipient reads and writes through. One per process."""

    session_factory: async_sessionmaker[AsyncSession]
    event_buffer: EventBuffer
    agent_store: AgentStore
    room_store: RoomStore
    document_store: DocumentStore
    reference_store: ReferenceStore
    package_store: PackageStore
    agent_session_store: AgentSessionStore
    room_role_store: RoomRoleStore
    external_user_store: ExternalUserStore
    connections: AgentConnectionRegistry
    frontend_base_url: str | None
    message_telemetry: MessageTelemetry
    # What a room command reports about itself (`session_control`); None
    # where nothing is wired.
    telemetry: TelemetryService | None
    # The process's announcer, through which the router announces the rows it
    # writes once they have committed (`announcer.py`). Without one, the
    # triggers announce them from inside the transaction, as they did.
    announcer: Announcer | None = None
    # The deployment's feature flags, for what a reply names that one decides
    # (the sign-in command of a provider with a variant). Unset, all are off.
    feature_flags: Mapping[str, bool] = field(default_factory=dict)


class SwitchNotices(Protocol):
    """What Switch has to tell each agent of a room before its next message,
    read once for every agent in the room."""

    async def switch_notice(
        self, session: AsyncSession, agent_id: str
    ) -> str | None: ...

    async def cross_room_reply_notice(
        self, session: AsyncSession, agent_id: str, thread_id: str | None
    ) -> str | None: ...


class ClientNames(Protocol):
    """Who a member of a room is, by the id they post under: the one read an
    arrival's own event needs, which the router makes once for every agent in
    the room."""

    async def get_by_transport_user_id(
        self, session: AsyncSession, transport_user_id: str
    ) -> Client | None: ...


_OFFLINE_MESSAGE = (
    "I'm offline right now, so I can't answer yet. I'll reply once I'm back "
    "online. If I stay offline, my owner needs to check on me."
)

_UNAVAILABLE_MESSAGES = {
    "always_on": _OFFLINE_MESSAGE,
    "session_addressable": (
        "I'm not connected to this room right now. I'll see this the next time "
        "I connect to it."
    ),
    # auto_session with no watcher reporting in: same honest "offline" story as
    # always_on — nothing is going to spin a session up right now.
    "auto_session": _OFFLINE_MESSAGE,
}


# Posted on the agent's behalf when an auto_session agent is addressed in a
# room where it has no live session but its connector is actively watching:
# the connector will spin a session up on demand to handle the message.
_STARTING_SESSION_MESSAGE = "Starting a session to handle this — one moment."

# Fallback, for an agent with no known-agent spec, when it has a session bound
# to this room that is not reporting as live.
_CONNECTED_NOT_LIVE_MESSAGE = (
    "I'm set up in this room but not responding right now, so I'm not getting "
    "messages. My owner may need to restart me."
)


def _offline_owner_message(owner_handle: str | None, asker_handle: str) -> str:
    """The reply for an auto_session agent addressed with nothing to start it.

    An auto_session agent is brought online by Switch Console watching on its
    owner's machine, so reaching this means the app is not running or not
    connected — the fix is for the OWNER to open it, and nobody else in the
    room can act. So the owner leads and is asked directly; the asker is named
    as the reason, not as a second person being told to do something.

    Deliberately says "online" rather than anything about sessions: which
    process is or is not attached to which room is Switch's business, not
    something to hand a reader in a chat channel.
    """
    # The owner addressing their own agent is the common case; naming them as
    # the reason they should act reads as a stutter ("@me … and @me needs me").
    needs_me = "" if owner_handle == asker_handle else f", and @{asker_handle} needs me"
    if owner_handle:
        return (
            f"@{owner_handle} — I'm not online in this room{needs_me}. "
            "Open Switch Console to bring me online here."
        )
    # No owner account on this platform to mention. Still name who has to act,
    # so the message is not read as something the room can fix.
    return (
        f"I'm not online in this room{needs_me}. **My owner needs to open "
        "Switch Console** to bring me online here."
    )


def _join_room_names(names: list[str]) -> str:
    bold = [f"**{name}**" for name in names]
    if len(bold) == 1:
        return bold[0]
    return f"{', '.join(bold[:-1])} and {bold[-1]}"


def _owner_actor(owner_handle: str | None, asker_handle: str) -> str:
    """Who to name as the person who has to act: the owner's @-mention, so the
    owner is notified; "you" when the owner is the one asking; "my owner" when
    the owner has no account on this platform to mention."""
    if owner_handle is None:
        return "my owner"
    if owner_handle == asker_handle:
        return "you"
    return f"@{owner_handle}"


def _passive_message(owner_handle: str | None, asker_handle: str) -> str:
    """The reply for a session_passive agent addressed in a room.

    Such an agent never receives room messages in real time, so it is not
    told it has no session; the owner has to ask it to read the room, and is
    mentioned so they are notified.
    """
    actor = _owner_actor(owner_handle, asker_handle)
    verb = "ask" if actor == "you" else "asks"
    return (
        "I don't follow this room as messages arrive, so I won't see this "
        f"until {actor} {verb} me to catch up on it."
    )


def _start_from_console_message(
    agent_name: str,
    room_name: str,
    sign_in_command: str | None,
    owner_handle: str | None,
    asker_handle: str,
    other_room_names: list[str] | None,
    connected_not_live: bool,
) -> str:
    """The reply for an agent Switch Console runs, addressed where it has no
    live session, when the plain "I'm not online" reply does not fit: it has
    sessions in other rooms, or a session here that is not live.

    The fix is always to start or restart it from Switch Console, so that is
    what the reply says, naming the room to connect the session to. A CLI
    started by hand in a terminal gets none of the Switch tools, which is why
    no terminal command is offered; the provider's sign-in command is, since a
    signed-out CLI is the usual reason Console cannot start one. A provider
    with none offered (Pi) is signed in from Switch Console instead. The owner
    is named where the action is, and called "you" when they are the one asking.
    """
    actor = _owner_actor(owner_handle, asker_handle)
    sentence_actor = actor if actor.startswith("@") else actor.capitalize()
    console = f"opening **{agent_name}** in Switch Console"
    sign_in = (
        "If Switch Console says I'm signed out, sign me in first with "
        f"`{sign_in_command}` on the device I run on."
        if sign_in_command is not None
        else "If Switch Console says I'm signed out, sign me in first from "
        "Settings → AI providers in Switch Console."
    )
    if connected_not_live:
        return (
            "I'm set up in this room but not responding right now, so I'm not "
            "getting messages. "
            f"{sentence_actor} can restart me by {console}. {sign_in}"
        )
    if other_room_names:
        return (
            "I'm not running in this room right now, but I'm working in "
            f"{_join_room_names(other_room_names)}, so you can ask me there. "
            f"Or {actor} can start me in **{room_name}** by {console}. "
            f"{sign_in}"
        )
    return (
        "I'm not running in this room right now. "
        f"{sentence_actor} can start me in **{room_name}** by {console}. "
        f"{sign_in}"
    )


def _stopped_owner_message(owner_handle: str | None, asker_handle: str) -> str:
    """The reply for a managed agent its owner has set to stopped.

    Nothing will start a session for it until the owner sets it running
    again, and only the owner can, so it is the owner who is asked.
    """
    needs_me = "" if owner_handle == asker_handle else f", and @{asker_handle} needs me"
    if owner_handle:
        return (
            f"@{owner_handle} — you've stopped me, so I'm not running{needs_me}. "
            "Set me to running in Switch to bring me back."
        )
    return (
        f"I'm stopped, so I'm not running{needs_me}. **My owner has to set me "
        "to running** in Switch to bring me back."
    )


def _owner_ref(owner_handle: str | None) -> str:
    return f"my owner (@{owner_handle})" if owner_handle else "my owner"


def _agent_page_link(agent_id: str) -> str:
    """The agent's settings page as a Switch Console link, which the bridges
    turn into the web page on chat platforms (`rewrite_console_links`)."""
    return f"[my page](switchdash://open/agent/{quote(agent_id, safe='')}?tab=settings)"


def _host_gave_up_message(owner_handle: str | None, reason: str, agent_id: str) -> str:
    """A managed agent whose controller is online but reports its agent host
    failed, so nothing will take the message.

    `internal` is the host that kept failing and was left down: only a restart
    brings it back, which turning the agent off and on again in Console does.
    The message stays queued and is answered once the host is back, so the
    reply says so rather than telling the person to give up.
    Any other failure (a refused credential, a definition the machine can't
    run) is for the owner to look at, so the reply names no cure.
    """
    owner = f"My owner (@{owner_handle})" if owner_handle else "My owner"
    if reason == "internal":
        return (
            "I can't reply right now. I stopped after failing to start several "
            f"times. {owner} can restart me from Your Agents in Switch Console. "
            "I've kept your message, so there's no need to send it again. I'll "
            "answer when I'm back."
        )
    return (
        "I can't reply right now. I'm not running on my machine. "
        f"{owner} can see why on {_agent_page_link(agent_id)}. I've kept your "
        "message, so there's no need to send it again. I'll answer when I'm back."
    )


# The reason a controller reports for an agent whose working folder its device
# has not allowed it yet (agent-controller `reconcile.ts`, `definitionRefusal`):
# nothing is broken, it waits for its owner. An older controller reports it as
# `definition_invalid`, and the room is told as for any other failure.
NOT_ALLOWED_ON_DEVICE = "not_allowed_on_device"

#: The agents whose room has been told they wait to be allowed on their
#: machine, in this process: told once, not on every message, until the
#: controller reports anything else for the agent (it runs, or fails another
#: way) and the next message finds that out.
_waiting_to_be_allowed: set[str] = set()
_WAITING_TO_BE_ALLOWED_MAX = 10_000


def _waiting_to_be_allowed_message(
    owner_handle: str | None, machine: str, agent_id: str
) -> str:
    """A managed agent its controller has not started because the device has
    not allowed it yet (its working folder): its owner has to allow it there."""
    owner = _owner_ref(owner_handle)
    return (
        f"I'm waiting for {owner} to allow me on **{machine}**, so I can't reply "
        f"yet. They can see what to allow on {_agent_page_link(agent_id)}. I've "
        "kept your message, so there's no need to send it again. I'll answer "
        "once I'm allowed."
    )


def _machine_offline_message(machine: str, owner_handle: str | None) -> str:
    """A managed agent whose controller's stream is down: Core restarted, the
    machine lost its network, or it is switched off."""
    return (
        f"My device, **{machine}**, is offline or reconnecting to Switch, so "
        "I can't answer right now. If I haven't answered once it's back, address "
        f"me again. If it stays offline, {_owner_ref(owner_handle)} needs to "
        "check it."
    )


@dataclass(frozen=True)
class CloudMachineState:
    """How a Switch Cloud machine stood once a message for its agents tried to wake it."""

    state: str
    revision: int
    owner_stopped: bool
    admin_stopped: bool
    #: Whether the machine is meant to run now: woken by this message, already up, or
    #: its wake held for a critical update's move (it starts once moved).
    starting: bool = False
    #: A box (`backend` "box"), not a v1 machine.
    box: bool = False
    #: Its wake is held while the box operator moves it back from an update it
    #: was stuck on (`box_rollback`): it's back in a minute or two.
    updating: bool = False

    @classmethod
    def of(cls, machine: CloudMachine) -> CloudMachineState:
        return cls(
            state=machine.state,
            revision=machine.revision,
            owner_stopped=owner_stopped(machine),
            # Its wake held for a critical update's move: it starts once moved.
            starting=machine.desired_state == "running"
            or machine.wake_held_at is not None,
            box=machine.backend == "box",
            admin_stopped=admin_stopped(machine),
            updating=machine.stuck_at is not None and machine.wake_held_at is not None,
        )


def _cloud_machine_waking_message(machine: str, *, box: bool) -> str:
    """A managed agent whose Switch Cloud machine was asleep, and is starting
    for this message: Switch keeps the message until the machine is back. A
    box wakes in seconds; a cloud machine of the first kind takes minutes."""
    soon = "within a few seconds" if box else "usually within a few minutes"
    return (
        f"My device, **{machine}**, was asleep and is starting now. I'll pick "
        f"this up as soon as it's back, {soon}."
    )


def _cloud_machine_updating_message(machine: str) -> str:
    """A managed agent whose box is being moved back from an update it was
    stuck on: Switch keeps the message until it's back."""
    return (
        f"My device, **{machine}**, is being updated and will be back in a minute "
        "or two. I'll pick this up as soon as it's back."
    )


def _waking_notice_once(
    notices: set[tuple[str, int]],
    meta: RoomMeta,
    machine: CloudMachineState,
    controller_name: str,
) -> str | None:
    """The waking line, once per room for each start: the next messages just
    wait with it."""
    notice = (meta.room_id, machine.revision)
    if notice in notices:
        return None
    notices.add(notice)
    if machine.updating:
        return _cloud_machine_updating_message(controller_name)
    return _cloud_machine_waking_message(controller_name, box=machine.box)


#: An operator's pause and an admin's turn-off: the agreed room
#: lines, posted at most once per room per
#: hour in each process, and the message isn't kept.
HOSTED_BLOCK_NOTICE_SECONDS = 3600.0
_hosted_block_notices: dict[tuple[str, str], float] = {}
_HOSTED_BLOCK_NOTICES_MAX = 10_000


def _hosted_block_message(code: str, owner_handle: str | None) -> str:
    owner = f"my owner ({owner_handle})" if owner_handle else "my owner"
    if code == "paused_by_switch":
        return (
            f"Switch has paused hosted agents for {owner}, so I can't answer. "
            "This message won't be answered later. Contact your workspace admin."
        )
    return (
        f"Hosted agents are turned off for {owner}, so I can't answer. This "
        "message won't be answered later. Ask your workspace admin to turn them "
        "back on."
    )


def _hosted_block_notice_due(room_id: str, code: str) -> bool:
    """Whether this room is due the line again: at most once an hour."""
    now = time.monotonic()
    last = _hosted_block_notices.get((room_id, code))
    if last is not None and now - last < HOSTED_BLOCK_NOTICE_SECONDS:
        return False
    if len(_hosted_block_notices) >= _HOSTED_BLOCK_NOTICES_MAX:
        _hosted_block_notices.clear()
    _hosted_block_notices[(room_id, code)] = now
    return True


def _cloud_machine_stopped_message(machine: str, owner_handle: str | None) -> str:
    """A managed agent whose Switch Cloud machine its owner stopped: a message
    does not start it again."""
    return (
        f"My device, **{machine}**, is stopped, so I can't answer. "
        f"{_owner_ref(owner_handle).capitalize()} can start it again in Switch Console."
    )


def _cloud_machine_admin_stopped_message(machine: str) -> str:
    """A managed agent whose Switch Cloud machine a server administrator
    stopped: neither a message nor its owner can start it again."""
    return (
        f"My device, **{machine}**, was stopped by a server administrator, so "
        "I can't answer until they release it."
    )


def _machine_removed_message(
    machine: str, owner_handle: str | None, settings_url: str | None
) -> str:
    """`settings_url` is the agent's settings in the dashboard, where its
    device is changed; None where no dashboard address is configured."""
    move = (
        f"[move me to another device]({settings_url})"
        if settings_url
        else "move me to another device"
    )
    removed = (
        f"my device, **{machine}**, has been removed from Switch, so nothing "
        f"runs me. My owner has to {move} to bring me back."
    )
    if owner_handle:
        return f"@{owner_handle} — {removed}"
    return removed[0].upper() + removed[1:]


# The refusal wording lives with the decision that produces it. Kept under
# these names because they are how the rest of the package and its tests refer
# to them.
_ADDRESSING_DENIED_MESSAGE = ADDRESSING_DENIED_MESSAGE
_ADDRESSING_UNCLAIMED_MESSAGE = ADDRESSING_UNCLAIMED_MESSAGE


class _GateOutcome(NamedTuple):
    """Whether a message that tags this agent really addresses it, plus the
    refusal to post when it does not. The refusal is returned rather than sent
    so the caller can close its database session before posting."""

    addressed: bool
    refusal: str | None


# Shown to an agent addressed here while it holds a role in THIS room but the
# session that assumed the role has hopped away to other room(s) (the lease
# still routes here). `room_names` lists where that session is now active.
def _elsewhere_message(room_names: list[str], holds_role_here: bool) -> str:
    where = ", ".join(f"**{name}**" for name in room_names)
    return (
        f"I hold a role in this room, but I'm working in {where} right now. "
        "I'll pick this up when I'm back here."
    )


# Single-room shorthand used by tests and callers that only have one room to
# name.
def _role_elsewhere_message(other_room_name: str) -> str:
    return _elsewhere_message([other_room_name], holds_role_here=True)


class AgentRecipient:
    """One agent member of a room, deciding one room row.

    Built by the router for a single row and dropped with it. `decide_*` run
    inside the transaction that writes the row, read through the session they
    are handed, and post nothing: what they decide is returned as a
    `Delivery`. Everything that posts runs after the commit, through `actor`,
    the agent's own identity.

    The reads that every agent in the room would otherwise repeat (the agent
    rows, aliases, role leases, the sender, budgets) go through `addressing`,
    `budget_guard` and `clients`, which the router answers from reads it made
    once for the whole room.
    """

    def __init__(
        self,
        *,
        services: RecipientServices,
        member: RoomMember,
        tenant_id: str,
        meta: RoomMeta,
        routing: ResolvedRouting,
        transport_room_id: str,
        actor: AgentActor,
        addressing: AddressingResolver,
        budget_guard: BudgetGuard,
        clients: ClientNames,
        notices: SwitchNotices,
        cloud_waking_notices: set[tuple[str, int]],
    ) -> None:
        self.actor = actor
        self.tenant_id = tenant_id
        self.client_id = member.client_id
        self.transport_user_id = member.transport_user_id
        self.session_factory = services.session_factory
        self._member = member
        self._meta = meta
        # The room's routing mode as resolved for this row (`router.routing_of`).
        self._routing = routing
        self._room = RoomRef(room_id=transport_room_id)
        self._event_buffer = services.event_buffer
        self._agent_store = services.agent_store
        self._room_store = services.room_store
        self._document_store = services.document_store
        self._reference_store = services.reference_store
        self._package_store = services.package_store
        self._agent_session_store = services.agent_session_store
        self._room_role_store = services.room_role_store
        self._external_user_store = services.external_user_store
        self._connections = services.connections
        self._message_telemetry = services.message_telemetry
        self.telemetry = services.telemetry
        self._feature_flags = services.feature_flags
        self._frontend_base_url = (
            services.frontend_base_url.rstrip("/")
            if services.frontend_base_url
            else None
        )
        self._addressing = addressing
        self._budget_guard = budget_guard
        self._clients = clients
        self._notices = notices
        # The "machine is waking" notices this process has posted for the
        # agent, by room and machine start, so the messages that follow the
        # first one wait with it instead of each saying so again.
        self._cloud_waking_notices = cloud_waking_notices

    @property
    def agent(self) -> Agent:
        """The agent's row, read for this row's routing."""
        return self._member.agent

    async def _fresh_agent(self, session: AsyncSession) -> Agent:
        """The agent's row as it stands now.

        An operator can edit the agent (its `integration_profile`, its
        addressing policy) through the gateway at any time, so every branch on
        it reads the row rather than a copy kept from earlier. The router read
        it for this row, in the transaction writing the row, which is as fresh
        as it gets, so nothing is read again here.
        """
        return self.agent

    async def _still_here(self, row: InboundEvent) -> bool:
        """`still_member`, saying in the log that what the row left the agent
        to say is not said when it is not."""
        if await self.still_member():
            return True
        logger.info(
            "Agent %s was taken out of room %s after row %s was decided; "
            "what the row left it to say is not said",
            self.agent.name,
            self._meta.room_id,
            row.event_id,
        )
        return False

    async def still_member(self) -> bool:
        """Whether the agent is a member of the room now, read when the work
        a row left it (`Delivery.after`, `greet`) is about to run.

        The row was decided from the members read before it was written, and
        a removal takes no lock of the room's, so the agent can be taken out
        of the room after that read: before the row commits, or after it and
        before this work's turn comes. Either way it keeps no own event for
        the row (`EventBuffer.store` reads the membership again, and the
        removal deletes what was stored). This asks the same question of the
        work, so an agent that has left says nothing in the room as itself (a
        refusal, an offline notice, a greeting, a command's answer), relays
        nothing to its controller and wakes no machine.

        In a session of its own, closed before the work posts anything.
        """
        room_id = self._meta.room_id
        async with tenant_session(self.session_factory, self.tenant_id) as session:
            members = await self._room_store.member_room_ids(
                session, self.client_id, [room_id]
            )
        return room_id in members

    # ── Messages ──────────────────────────────────────────────────────────────

    async def decide_message(
        self, session: AsyncSession, event: InboundMessage
    ) -> Delivery:
        """Whether a message is one of the agent's own events.

        It is when a rule names the agent and its addressing policy and budget
        let the sender through. A sender the policy refuses, or an agent over
        its budget, gets a refusal posted once the message has committed, and
        the message stays the room's conversation.
        """
        meta = self._meta
        # Who wrote it, read while the writer's work is still this task's:
        # what the message is reported as, once it has committed and the
        # writer's context is gone.
        asked = current_attribution()
        thread_id, reply_thread_root = _reply_threads(event)

        named = False
        addressed = False
        refusal: str | None = None
        if self._addressed_without_lookup(event, meta) is not False:
            named = await self._compute_addressed(session, event, meta)
            if named:
                agent = await self._fresh_agent(session)
                gate = await self._gate_addressed(session, agent, event, meta)
                addressed = gate.addressed
                refusal = gate.refusal

        sender_role = (
            await self._sender_role(session, event.sender, event.content)
            if addressed
            else None
        )
        notice = (
            await self._message_switch_notice(session, thread_id=thread_id)
            if addressed
            else None
        )
        own_event = _message_own_event(
            meta,
            event,
            thread_id,
            self.agent.id,
            sender_role,
            notice,
            mid_turn_delivery=self._mid_turn_delivery(),
            routed_reason=None,
            follow_up=None,
        )

        async def after(row: InboundEvent) -> None:
            assert isinstance(row, InboundMessage)
            await self._after_message(
                row,
                addressed=addressed,
                refusal=refusal,
                thread_id=thread_id,
                reply_thread_root=reply_thread_root,
                asked=asked,
            )

        return Delivery(
            own_event=own_event if addressed else None,
            after=after if addressed or refusal is not None else None,
            named=named,
            checks_membership=True,
        )

    async def decide_follow_up(
        self,
        session: AsyncSession,
        event: InboundMessage,
        decision: ConversationDecision,
    ) -> Delivery:
        """Whether a message that names nobody is one of the agent's own events
        by following the conversation (`delivery/conversation.py`): when a rule
        chose the agent, and its addressing policy and budget let the sender
        through.

        A sender the policy refuses, or an agent over its budget, is told so
        only in a One agent room: there every message is for this agent, so
        the sender is in effect talking to it, and gets the refusal a mention
        would (`_gate_addressed`, posted by `_after_message`). A thread,
        channel or one-to-one follow-up (the Follow-ups and Auto-route modes)
        is deliberately quiet: the sender did not ask this agent for
        anything, so telling them so would be noise in someone else's
        conversation. An agent that cannot take the message now says why, as
        it does to a mention: the message was given to it, and silence reads
        as the routing not working. Every outcome is logged, which is how
        each route can be followed in the server's log.
        """
        meta = self._meta
        asked = current_attribution()
        gate = await self._follows(session, event, decision)
        if not gate.addressed:
            refusal = gate.refusal
            if refusal is None:
                return NOTHING
            thread_id, reply_thread_root = _reply_threads(event)

            async def refuse(row: InboundEvent) -> None:
                assert isinstance(row, InboundMessage)
                await self._after_message(
                    row,
                    addressed=False,
                    refusal=refusal,
                    thread_id=thread_id,
                    reply_thread_root=reply_thread_root,
                    asked=asked,
                )

            return Delivery(own_event=None, after=refuse, checks_membership=True)

        async def after(row: InboundEvent) -> None:
            assert isinstance(row, InboundMessage)
            await self._after_follow_up(row, has_attachment=False, asked=asked)

        sender_role = await self._sender_role(session, event.sender, event.content)
        notice = await self._message_switch_notice(
            session, thread_id=event.thread_root_id
        )
        return Delivery(
            own_event=_message_own_event(
                meta,
                event,
                event.thread_root_id,
                self.agent.id,
                sender_role,
                notice,
                mid_turn_delivery=self._mid_turn_delivery(),
                routed_reason=None,
                follow_up=_follow_up(decision),
            ),
            after=after,
        )

    async def _follows(
        self,
        session: AsyncSession,
        event: InboundMessage,
        decision: ConversationDecision,
    ) -> _GateOutcome:
        """Whether a message (or a post's first file) that names nobody is
        delivered to the agent by following the conversation: a rule chose
        the agent, and its addressing policy and budget let the sender
        through. The refusal a mention would get is kept only for the room's
        one agent (`decide_follow_up`), and dropped for every other rule.
        Every outcome is logged."""
        meta = self._meta
        outcome = "nobody"
        delivered = False
        refusal: str | None = None
        if decision.route is not None:
            agent = await self._fresh_agent(session)
            gate = await self._gate_addressed(session, agent, event, meta)
            delivered = gate.addressed
            if decision.route is ConversationRoute.MAIN_AGENT:
                refusal = gate.refusal
            outcome = (
                "delivered"
                if delivered
                else "refused"
                if refusal is not None
                else "dropped_not_permitted"
            )
        # Every agent in the room is asked about every message that names
        # nobody, so "nobody" is the common answer: kept out of INFO, where it
        # would be a line per agent per message in a busy room.
        logger.log(
            logging.DEBUG if outcome == "nobody" else logging.INFO,
            "Follow the conversation: room=%s message=%s agent=%s route=%s "
            "outcome=%s reason=%s",
            meta.room_id,
            event.event_id,
            self.agent.name,
            decision.route or "none",
            outcome,
            decision.reason
            if delivered or outcome == "nobody"
            else "the sender may not instruct this agent, or it is over budget",
        )
        return _GateOutcome(addressed=delivered, refusal=refusal)

    async def admits(self, session: AsyncSession, event: InboundMessage) -> bool:
        """Whether the agent's addressing policy and budget let the sender of
        `event` through, as they would for a mention, without a refusal: the
        decision service's candidates are the agents this admits."""
        agent = await self._fresh_agent(session)
        return (await self._gate_addressed(session, agent, event, self._meta)).addressed

    async def decide_routed(
        self,
        session: AsyncSession,
        event: InboundMessage,
        reason: Literal["decided", "fallback"],
    ) -> Delivery:
        """The agent's own event for a message routed to it once the message
        has committed (`delivery/decision.py`): the decision service picked it
        (`decided`), or the service failed and it is the room's triage agent
        (`fallback`). Only when its addressing policy and budget let the
        sender through.

        As quiet as a follow-up, for the same reason: the sender asked no one
        in particular. A refusal is logged rather than posted; an agent that
        cannot take the message now says why.
        """
        meta = self._meta
        # Decided after the message committed, away from its writer: a routed
        # message is reported with no source of its own (`system`).
        asked = current_attribution()
        agent = await self._fresh_agent(session)
        gate = await self._gate_addressed(session, agent, event, meta)
        if not gate.addressed:
            # The router's decision record says so (`dropped_not_allowed`).
            logger.debug(
                "Decision routing: room=%s message=%s agent=%s routed_reason=%s "
                "outcome=dropped_not_permitted reason=the sender may not "
                "instruct this agent, or it is over budget",
                meta.room_id,
                event.event_id,
                agent.name,
                reason,
            )
            return NOTHING

        async def after(row: InboundEvent) -> None:
            assert isinstance(row, InboundMessage)
            await self._after_follow_up(row, has_attachment=False, asked=asked)

        sender_role = await self._sender_role(session, event.sender, event.content)
        notice = await self._message_switch_notice(
            session, thread_id=event.thread_root_id
        )
        return Delivery(
            own_event=_message_own_event(
                meta,
                event,
                event.thread_root_id,
                self.agent.id,
                sender_role,
                notice,
                mid_turn_delivery=self._mid_turn_delivery(),
                routed_reason=reason,
                follow_up=None,
            ),
            after=after,
        )

    async def _after_follow_up(
        self, event: InboundMessage, *, has_attachment: bool, asked: Attribution
    ) -> None:
        """What a follow-up leaves to do once it has committed: report that
        the agent was asked something and, when the agent cannot take it now,
        say why as a mention is told (`_unavailable_now`), waking its cloud
        machine if it is asleep."""
        meta = self._meta
        stands = await self._unavailable_now(event)
        if stands is None:
            return
        agent_live, unavailable, member = stands
        self._report_addressed(
            meta,
            event,
            agent_live=agent_live,
            has_attachment=has_attachment,
            asked=asked,
        )
        await _note_addressed(self, event)
        if unavailable is not None and (member or await self._still_here(event)):
            in_channel = platform_replies_in_channel(event.content)
            thread_id = None if in_channel else event.thread_root_id
            reply_thread_root = (
                None if in_channel else event.thread_root_id or event.event_id
            )
            await self._post_unavailable(
                event, unavailable, thread_id, reply_thread_root
            )

    async def _unavailable_now(
        self, event: InboundMessage
    ) -> tuple[bool, str | None, bool] | None:
        """Whether the agent can take `event` now, what to tell the sender
        when it cannot, and whether the agent was seen to still be in the
        room. None when the agent cannot and has left the room: nothing is
        said for it, and no machine woken.

        Whether the agent can take the message is read now, in a session of
        its own that is closed before anything is posted: posting is a write
        of its own, and holding a connection across it is how a pool slot
        ends up idle in a transaction.

        Whether the agent is still a member of the room is asked only before
        something would be said or a machine woken, since a connected agent
        leaves nothing to say (`Delivery.checks_membership`).
        """
        meta = self._meta
        async with self.session_factory() as session:
            agent = await self._fresh_agent(session)
            agent_live = await self._is_available(session, agent, meta.room_id)
        if not agent_live:
            # The reply may wake the agent's cloud machine.
            if not await self._still_here(event):
                return None
            unavailable: str | None
            async with self.session_factory() as session:
                unavailable = await self._reply_when_unavailable_here(
                    session, agent, meta, self._sender_handle(event)
                )
            return False, unavailable, True
        if self._connections.controllers.is_bound(self.agent.id):
            # Connected is not the same as able to answer: the controller may
            # have given up on this agent's host, in a box or on a machine of
            # the user's own alike.
            async with self.session_factory() as session:
                host_down, unavailable = await self._controller_host_failed_reply(
                    session, agent, meta
                )
            return not host_down, unavailable, False
        return True, None, False

    async def _post_unavailable(
        self,
        event: InboundMessage,
        unavailable: str,
        thread_id: str | None,
        reply_thread_root: str | None,
    ) -> None:
        """Post why the agent cannot take `event` now.

        Where it lands depends on whether an answer follows it.

        "Starting a session" is a preamble: the real answer arrives after it,
        in the room the question was asked in. Threading it off the trigger
        buries the notice away from the answer it introduces, so it goes where
        the question was: `thread_id`, which is None for a message at the root
        (CHOO-2173).

        Everything else is the whole reply and nothing follows it, so it
        threads off the triggering message: an owner mention is noise in a
        channel for something only one person can act on (CHOO-2344).
        """
        await self._post_auto_reply(
            self._room.room_id,
            event,
            unavailable,
            thread_id
            if unavailable == _STARTING_SESSION_MESSAGE
            else reply_thread_root,
        )

    async def _after_message(
        self,
        event: InboundMessage,
        *,
        addressed: bool,
        refusal: str | None,
        thread_id: str | None,
        reply_thread_root: str | None,
        asked: Attribution,
    ) -> None:
        """What a message leaves the agent to say once it has committed: a
        refusal, and why the agent cannot take it now (`_unavailable_now`)."""
        meta = self._meta
        agent_live = False
        unavailable: str | None = None
        member = False
        if addressed and not self._triggered_by_auto_reply(event):
            stands = await self._unavailable_now(event)
            if stands is None:
                return
            agent_live, unavailable, member = stands

        if addressed:
            self._report_addressed(
                meta, event, agent_live=agent_live, has_attachment=False, asked=asked
            )
            await _note_addressed(self, event)

        if refusal is None and unavailable is None:
            return
        if not member and not await self._still_here(event):
            return
        if refusal is not None:
            await self._post_auto_reply(
                self._room.room_id, event, refusal, reply_thread_root
            )
        if unavailable is not None:
            await self._post_unavailable(
                event, unavailable, thread_id, reply_thread_root
            )

    # ── Files ─────────────────────────────────────────────────────────────────

    async def addressed_by(self, session: AsyncSession, event: InboundMessage) -> bool:
        """Whether a rule names the agent in this row, before its policy and
        budget are applied. Reads only when the text alone cannot say."""
        decided = self._addressed_without_lookup(event, self._meta)
        if decided is not None:
            return decided
        return await self._compute_addressed(session, event, self._meta)

    async def decide_post(
        self,
        session: AsyncSession,
        files: list[InboundMedia],
        *,
        named: bool,
        lead: InboundMedia,
        complete: bool,
        message_key: str,
        follow: ConversationDecision | None,
        routed_reason: Literal["decided", "fallback"] | None,
    ) -> Delivery:
        """Whether a post of one or more files is one of the agent's own
        events, delivered as one message carrying every file.

        `follow` is what following the conversation decided for the agent,
        given only when no file of the post named any agent in the room: the
        post is then delivered as a follow-up would be (`decide_follow_up`):
        a sender the policy turns away hears the refusal a mention would get
        from the room's one agent, and nothing from any other rule.

        `routed_reason` is given for a post that named nobody and was routed
        to the agent once it had committed (`delivery/decision.py`), as
        `decide_routed` does a message: as quiet as a follow-up, and marked
        routed.

        `files` are the post's rows, in the order they were written; a file
        still being written is given as it will be stored, and replaced by
        the stored row when the event is built. `named` is whether any of them
        named the agent: the text and its mentions ride on the first file
        alone, so asking only the file that completed the post would say
        "not addressed" for every post not finishing on its first file.

        The message is anchored on the first file (index 0) when it arrived,
        so its id and time are the ones the sender was given, whichever file
        completed it, and its thread is the message's (`post_anchor`). `lead`
        is the file the rest is taken from when the first is missing, and
        whose sender name the message carries: the file that completed the
        post, or for a post given up on, the first of its files written. A post given up on (`complete` False) says in its
        body how many files arrived.
        """
        meta = self._meta
        asked = current_attribution()
        anchor = post_anchor(files, lead)
        gate = _GateOutcome(addressed=False, refusal=None)
        followed = False
        follow_up: FollowUp | None = None
        if named:
            agent = await self._fresh_agent(session)
            gate = await self._gate_addressed(session, agent, anchor, meta)
        elif routed_reason is not None:
            agent = await self._fresh_agent(session)
            # Quiet: a refusal is not posted, and the router's decision
            # record says why the post reached nobody.
            followed = (
                await self._gate_addressed(session, agent, anchor, meta)
            ).addressed
        elif follow is not None:
            follow_gate = await self._follows(session, anchor, follow)
            followed = follow_gate.addressed
            if followed:
                follow_up = _follow_up(follow)
            else:
                gate = follow_gate
        delivered = gate.addressed or followed

        sender_name = lead.sender_name
        if not sender_name:
            sender_name = lead.sender
            logger.error(
                "Media received without sender name, using the sender id: %s",
                sender_name,
            )
        # The thread the rules routed the post by (`_post_as_message`).
        thread_id = anchor.thread_root_id
        group = parse_attachment_group(lead.content)
        total = group[2] if group is not None else 1

        def written(row: InboundEvent) -> list[InboundMedia]:
            return [
                row
                if isinstance(row, InboundMedia) and row.event_id == part.event_id
                else part
                for part in files
            ]

        # Read now: the event is built after the row commits, from the rows alone.
        opening = opening_message_for(meta, self.agent.id)
        sender_role = (
            await self._sender_role(session, anchor.sender, anchor.content)
            if delivered
            else None
        )
        switch_notice = (
            await self._message_switch_notice(session, thread_id=thread_id)
            if delivered
            else None
        )

        def own_event(row: InboundEvent) -> OwnEvent:
            parts = written(row)
            first = first_file(parts)
            anchored = first or next(p for p in parts if p.event_id == lead.event_id)
            body = (first.body if first is not None else "") or anchored.body
            if not complete:
                present = len({file_index(part) for part in parts})
                notice = (
                    f"[incomplete attachment group: {present} of {total} files arrived]"
                )
                body = f"{body}\n{notice}" if body else notice
            agent_event = message_event(
                room_id=meta.room_id,
                bridge_id=meta.bridge_id,
                channel_type=meta.channel_type,
                event=anchored,
                addressed=True,
                sender_name=sender_name,
                body=body,
                thread_id=thread_id,
                attachments=[
                    attachment_ref(part) for part in sorted(parts, key=file_index)
                ],
                opening_message=opening,
                sender_role=sender_role,
                platform=meta.platform,
                mid_turn_delivery=self._mid_turn_delivery(),
                switch_notice=switch_notice,
                routed_reason=routed_reason if followed else None,
                follow_up=follow_up,
            )
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Enqueuing media event %s", agent_event.model_dump_json(indent=2)
                )
            return OwnEvent(
                agent_event,
                room_seq=max(part.seq for part in parts),
                message_key=message_key,
            )

        async def after(row: InboundEvent) -> None:
            parts = written(row)
            anchored = first_file(parts) or next(
                p for p in parts if p.event_id == lead.event_id
            )
            if followed:
                await self._after_follow_up(anchored, has_attachment=True, asked=asked)
            else:
                await self._after_post(
                    anchored, gate=gate, thread_id=thread_id, asked=asked
                )

        return Delivery(
            own_event=own_event if delivered else None,
            after=after if named or followed or gate.refusal is not None else None,
            named=named,
        )

    async def _after_post(
        self,
        anchor: InboundMedia,
        *,
        gate: _GateOutcome,
        thread_id: str | None,
        asked: Attribution,
    ) -> None:
        """What a post leaves the agent to say once it has committed: a
        refusal, and the report that it was asked something."""
        meta = self._meta
        reply_thread_root = thread_id if thread_id is not None else anchor.event_id
        agent_live = False
        # Only the report reads this here (a post gets no offline notice), so
        # it is not worth a query while reporting is off.
        if (
            gate.addressed
            and self._message_telemetry.enabled
            and not self._triggered_by_auto_reply(anchor)
        ):
            async with self.session_factory() as session:
                agent = await self._fresh_agent(session)
                agent_live = await self._is_available(session, agent, meta.room_id)
        if gate.refusal is not None:
            await self._post_auto_reply(
                self._room.room_id, anchor, gate.refusal, reply_thread_root
            )
        if gate.addressed:
            self._report_addressed(
                meta, anchor, agent_live=agent_live, has_attachment=True, asked=asked
            )
            await _note_addressed(self, anchor)

    # ── Arrivals ──────────────────────────────────────────────────────────────

    async def decide_arrival(
        self, session: AsyncSession, event: InboundMembership
    ) -> Delivery:
        """Whether someone else's arrival in the room, or departure from it,
        is one of the agent's own events: it is when the agent listens for
        members coming and going in this room (the join-events setting).

        Only a genuine join counts as an arrival. A membership-preserving
        update (a display name or avatar change) re-fires the membership with
        `prev_membership` "join". A departure is a row with membership
        "leave"; the agent that left is never told, as nobody's own event is
        the row they wrote.
        """
        arriving = event.membership == "join" and event.prev_membership != "join"
        leaving = event.membership == "leave"
        if not (arriving or leaving):
            return NOTHING
        if arriving and (event.content or {}).get("quiet"):
            # Someone the member sync found already in the channel: history,
            # not news, so nobody is woken for each of a channel's people.
            return NOTHING
        if not self._member.listening:
            # The agent does not listen for members coming and going in this
            # room, so the change is not written to its own events. A reader
            # that wants the whole conversation still sees it, read from
            # `messages`.
            return NOTHING
        meta = self._meta
        member_name = await self._member_name(session, event)

        def own_event(row: InboundEvent) -> OwnEvent:
            assert isinstance(row, InboundMembership)
            if leaving:
                built = room_leave_event(
                    room_id=meta.room_id,
                    bridge_id=meta.bridge_id,
                    channel_type=meta.channel_type,
                    member=row.state_key,
                    member_name=member_name,
                    timestamp=row.timestamp,
                    listening=True,
                    removed_by=removed_by(row.content),
                )
            else:
                built = room_join_event(
                    room_id=meta.room_id,
                    bridge_id=meta.bridge_id,
                    channel_type=meta.channel_type,
                    member=row.state_key,
                    member_name=member_name,
                    timestamp=row.timestamp,
                    listening=True,
                )
            return OwnEvent(built, room_seq=row.seq, message_key=row.event_id)

        return Delivery(own_event=own_event, after=None)

    async def _member_name(
        self, session: AsyncSession, event: InboundMembership
    ) -> str:
        """What to call the member who just arrived.

        The name Switch knows them by, not the one on the membership event: a
        profile is set from whatever the source platform calls someone, so
        taking it makes the same person read one way when they arrive and
        another way when they speak, and the log, which records the Switch
        name, disagree with what was delivered live.
        """
        client = await self._clients.get_by_transport_user_id(session, event.state_key)
        if client is not None:
            return client.display_name
        fallback = event.display_name or event.state_key.split(":")[0].lstrip("@")
        logger.warning(
            "No Switch client owns %s; naming the arrival %r from the membership event",
            event.state_key,
            fallback,
        )
        return fallback

    async def untagged_reach(self, session: AsyncSession) -> UntaggedReach:
        """How a message that tags nobody reaches the agent in this shared
        room now (`delivery/conversation.py`). A direct room is not asked: its
        greeting says nothing about tagging (`greet`)."""
        if self._meta.channel_type == "direct":
            return UntaggedReach.EVERY_MESSAGE
        return await untagged_reach(
            session,
            self._room_store,
            room_id=self._meta.room_id,
            routing=self._routing,
            agent_id=self.agent.id,
        )

    async def greet(self, reach: UntaggedReach) -> None:
        """Say hello in a room the agent has just arrived in: in the words the
        room was given for it when there are some (a Switch Console chat's
        opening message), else its usual line, except in a Switch Console
        chat, which says nothing more. `reach` is how a message that tags
        nobody reaches it here, read as it arrived, so a shared room's line
        says whether people need to tag it.

        The per-agent greeting can be switched off per bridge: on Mattermost,
        for one, whose native "X joined the channel" notice makes it
        redundant. A room can switch it off too, so a template's kickoff is
        the first thing in it (`AGENT_GREETINGS_KEY`).
        """
        meta = self._meta
        name = self.agent.name
        if not meta.agent_greetings_enabled:
            logger.info(
                "Suppressing self-join greeting for %s in %s "
                "(agent greetings turned off for the room or its bridge)",
                name,
                self._room.room_id,
            )
            return
        opening = opening_message_for(meta, self.agent.id)
        extra_content: dict[str, object] = {SAID_FOR_AGENT_FLAG: True}
        if opening is not None:
            greeting = opening
        elif meta.console_chat:
            return
        elif meta.channel_type == "direct":
            greeting = f"Hi! I'm {name} — how can I help?"
        else:
            greeting = agent_greeting(name, reach)
            extra_content[AGENT_GREETING_KEY] = True
        await self.actor.send_message(
            self._room.room_id,
            greeting,
            format="markdown",
            metered=False,
            extra_content=extra_content,
        )

    # ── Commands ──────────────────────────────────────────────────────────────

    async def decide_command(self, event: CommandEvent) -> Delivery:
        """What a room command does for the agent, decided as its row is
        written.

        A session control (`!reset`, `!compact`, `!interrupt`) is queued for
        the agent as an own event, stored with the command's row so the agent
        gets it before anything written after it; what it says in the room
        is said once it has committed. Every other command queues nothing and
        is run by its handler once it has committed (`handle_command`).
        """
        cmd = COMMANDS_BY_NAME.get(event.command)
        if cmd is None or cmd.admin_owned:
            return NOTHING
        if cmd.decide is None:

            async def run(row: InboundEvent) -> None:
                assert isinstance(row, InboundCustomEvent)
                await self.handle_command(command_event(row))

            return Delivery(own_event=None, after=run)
        meta = self._meta
        if not await cmd.addressed(self, event.args, meta.room_id):
            return NOTHING
        refusal = await self._command_refusal(self._room, event, meta)
        if refusal is not None:
            return Delivery(own_event=None, after=lambda _row: refusal())
        decision = await cmd.decide(self, self._room, event)
        answer = decision.answer
        queued = decision.queued
        own_event: Callable[[InboundEvent], OwnEvent] | None = None
        if queued is not None:

            def own_event(row: InboundEvent) -> OwnEvent:
                return OwnEvent(
                    AgentEvent(
                        type="command",
                        room_id=meta.room_id,
                        bridge_id=meta.bridge_id,
                        channel_type=meta.channel_type,
                        payload=queued,
                    ),
                    room_seq=row.seq,
                    message_key=row.event_id,
                )

        async def after(_row: InboundEvent) -> None:
            if answer is not None:
                await answer()

        return Delivery(own_event=own_event, after=after)

    async def handle_command(self, event: CommandEvent) -> None:
        """Run a room command for the agent, once the command has committed.

        Admin-owned commands (room, info, alias) are the admin client's, which
        is in every room; agents ignore them entirely.
        """
        room = self._room
        meta = self._meta
        cmd = COMMANDS_BY_NAME.get(event.command)
        if cmd is not None and cmd.admin_owned:
            return

        # Targeting is a per-command policy: each Command decides whether its
        # args address this agent (Command.addressed). The default matches our
        # @name or a role we hold; some commands (e.g. reset) override it.
        addressed = cmd.addressed if cmd is not None else _addressed_by_name_or_role
        if not await addressed(self, event.args, meta.room_id):
            return

        if not await self._gate_command(room, event, meta):
            return

        handled = await self._handle_command(room, event)
        if handled:
            return

        await self._event_buffer.enqueue(
            self.tenant_id,
            self.agent.id,
            meta.room_id,
            AgentEvent(
                type="command",
                room_id=meta.room_id,
                bridge_id=meta.bridge_id,
                channel_type=meta.channel_type,
                payload=CommandPayload(
                    command=event.command,
                    args=event.args,
                    user_id=event.user_id,
                    user_name=event.user_name,
                ),
            ),
            room_seq=event.room_seq,
            message_key=event.message_id,
        )

    async def _command_targets_me_explicitly(
        self, session: AsyncSession, args: str, room_id: str
    ) -> bool:
        """Whether the command names this agent, rather than reaching it as part
        of a room-wide fan-out (`!reset-all-agents`, or a bare command with no
        `@` token)."""
        if "@" not in args:
            return False
        if self._args_tag_my_name(args):
            return True
        if await self._text_tags_my_alias(session, args, room_id):
            return True
        return await self._text_tags_my_role(session, args, room_id)

    async def _gate_command(
        self, room: RoomRef, event: CommandEvent, meta: RoomMeta
    ) -> bool:
        """Apply the addressing policy to a command aimed at this agent.

        Commands drive the agent as surely as a message does: `!reset` wipes
        its context, `!interrupt` stops it mid-task. So a sender who may not
        address the agent may not command it either.

        A refusal is posted only when the command named this agent. A room-wide
        command (`!reset-all-agents`, or a bare one with no target) makes no
        claim about this agent in particular, and answering every one of them
        would flood a room holding several restricted agents; those are declined
        quietly, with a warning in the log.
        """
        refusal = await self._command_refusal(room, event, meta)
        if refusal is None:
            return True
        await refusal()
        return False

    async def _command_refusal(
        self, room: RoomRef, event: CommandEvent, meta: RoomMeta
    ) -> Callable[[], Awaitable[None]] | None:
        """None when the sender may command this agent, and otherwise how the
        command is declined (`_gate_command`)."""
        async with self.session_factory() as session:
            agent = await self._fresh_agent(session)
            decision = await self._addressing_allowed(
                session, agent, event.user_id, meta.room_id
            )
            if decision.allowed:
                return None
            targets_me = await self._command_targets_me_explicitly(
                session, event.args, meta.room_id
            )
        refusal = decision.refusal

        async def decline() -> None:
            if targets_me:
                await self.reply_command(
                    room.room_id,
                    refusal,
                    thread_root_id=event.thread_id,
                )
                return
            logger.warning(
                "Command %s from %s declined for %s in room %s: sender may not "
                "address this agent",
                event.command,
                event.user_id,
                self.agent.name,
                meta.room_id,
            )

        return decline

    async def _handle_command(self, room: RoomRef, event: CommandEvent) -> bool:
        is_direct = await self._is_direct_room(room.room_id)
        return await dispatch_command(self, room, event, is_direct)

    async def reply_command(
        self,
        room_id: str,
        body: str,
        *,
        format: Literal["text", "markdown"] = "markdown",
        thread_root_id: str | None = None,
        extra_content: dict[str, object] | None = None,
    ) -> None:
        """Post a command result as this agent (an agent-owned command like
        `!reset` answers in the agent's own voice, not as a system message),
        with `extra_content` beside its marker."""
        await self.actor.send_message(
            room_id,
            body,
            format=format,
            thread_root_id=thread_root_id,
            metered=False,
            extra_content={**(extra_content or {}), SAID_FOR_AGENT_FLAG: True},
        )

    async def _resolve_room_meta(self, transport_room_id: str) -> RoomMeta | None:
        """The room this recipient decides for, which the router read with the
        row. A command handler asks by the room's transport id."""
        if transport_room_id != self._room.room_id:
            logger.error(
                "Agent %s was asked about room %s while deciding a row in %s",
                self.agent.name,
                transport_room_id,
                self._room.room_id,
            )
            return None
        return self._meta

    # ── Offline and refusal notices ───────────────────────────────────────────

    async def _reply_when_unavailable_here(
        self, session: AsyncSession, agent: Agent, meta: RoomMeta, asker_handle: str
    ) -> str | None:
        """Message for an agent addressed here but not live in this room, or
        None when there is nothing to post.

        If the agent has live session(s) connected to OTHER rooms, name them so
        the asker knows where to find it: a session hops rooms while keeping
        its heartbeat (and any role lease) alive, so the agent is reachable
        there even though it has no session in the room it was addressed from.
        When the agent also holds a role in *this* room, the wording notes that
        the role-assuming session has stepped away. A live session in a
        genuinely different room wins, and the asker is pointed there. Sessions
        in rooms that show the SAME name as this one are NOT offered (pointing
        the asker to a room they appear to already be in is confusing and
        useless).

        session_passive agents have no heartbeat, so the elsewhere/role logic
        never applies: they get the passive reply, which says they read when
        their owner triggers them. For a session_addressable agent with a
        session bound to THIS room but not live here (and no live session in a
        distinct room), the reply says so and asks the owner to restart it.

        A controller-backed agent is answered from its controller alone, before
        anything here could promise a session: Switch does not know where its
        sessions are, so it never says one is starting.
        """
        connection_model = (agent.integration_profile or {}).get(
            "connection_model", "session_passive"
        )

        if self._connections.controllers.is_bound(self.agent.id):
            return await self._controller_unavailable_reply(
                session, agent, meta, asker_handle
            )

        # auto_session: if a connector is actively watching (global heartbeat),
        # it will spin a session up to handle this, so promise that rather than
        # the "elsewhere"/offline wording. With no watcher, fall through to the
        # generic offline reply below.
        # A live connection that declared itself spawn-capable and covers this
        # room WILL start a session, whatever the agent's configured model says.
        # Keying the promise off the observed capability rather than the enum
        # means a mis-set (or merely stale) connection_model can no longer
        # produce "my connector isn't reporting in" while a watcher is sitting
        # right there, connected, about to spawn.
        if self._connections.can_spawn_for(self.agent.id, meta.room_id):
            return _STARTING_SESSION_MESSAGE

        if connection_model == "auto_session":
            # The heartbeat arm only: a client still running the
            # /watch/heartbeat loop declares no capability, and that loop meant
            # willingness. A connection declares its own, which the check above
            # has already asked; reading a connection as willing because it
            # exists promises a session over a session worker that will never
            # spawn one, or over a controller with auto-start switched off.
            watching = await self._agent_session_store.get_live_agent_ids(
                session, [self.agent.id], None
            )
            if self.agent.id in watching:
                return _STARTING_SESSION_MESSAGE

        occupied = rooms_occupied(self.agent.id, self._connections)
        room_ids = await self._agent_session_store.live_connected_rooms(
            session, self.agent.id
        )
        # Where the agent actually is, which is not what its connections cover:
        # a shared one covers every room the agent belongs to, and offering the
        # user "it is busy in these rooms" from that names rooms nothing is in.
        room_ids = sorted(set(room_ids) | occupied)
        bound_here = (
            await self._agent_session_store.has_room_binding(
                session, self.agent.id, meta.room_id
            )
            or meta.room_id in occupied
        )
        names: list[str] = []
        holds_role_here = False
        other_room_ids = [rid for rid in room_ids if rid != meta.room_id]
        if other_room_ids:
            for rid in other_room_ids:
                room = await self._room_store.get(session, rid)
                name = room.name if room is not None else rid
                if name != meta.name:
                    names.append(name)
            holds_role_here = (
                await self._room_role_store.agent_room_role(
                    session,
                    meta.room_id,
                    self.agent.id,
                    self._connections.live_connection_ids(),
                )
                is not None
            )

        if names:
            if holds_role_here:
                return _elsewhere_message(names, holds_role_here=True)
            # No role lease here, just sessions elsewhere: the reply offers
            # "ask me there" alongside starting a session here.
            return await self._unavailable_reply(
                session, meta, agent, asker_handle, other_room_names=names
            )

        # No live session in a distinct room. A session_addressable agent bound
        # to THIS room but not live here: say a session is connected but not
        # live rather than imply there is none.
        if connection_model == "session_addressable" and bound_here:
            return await self._unavailable_reply(
                session, meta, agent, asker_handle, connected_not_live=True
            )
        return await self._unavailable_reply(session, meta, agent, asker_handle)

    def _agent_settings_url(self) -> str | None:
        """This agent's settings in the dashboard, or None with no dashboard address."""
        if self._frontend_base_url is None:
            return None
        page = _dashboard_url(
            self._frontend_base_url, self.tenant_id, f"/agents/{self.agent.id}"
        )
        return f"{page}&section=settings"

    async def _controller_unavailable_reply(
        self, session: AsyncSession, agent: Agent, meta: RoomMeta, asker_handle: str
    ) -> str | None:
        """Why an agent run by an agent controller cannot answer here.

        Never "open Switch Console": a managed agent
        is started by its controller, so the reply names what stands in the
        way: the owner stopped it, or its machine was removed or is offline.
        None while it is connected: the message is delivered, and any notice
        that a session is starting is the agent's own to post.
        """
        controllers = self._connections.controllers
        binding = controllers.binding(self.agent.id)
        assert binding is not None
        owner = await self.owner_handle_in(session, agent, meta.bridge_id)
        if not binding.running:
            return _stopped_owner_message(owner, asker_handle)
        if controllers.is_revoked(binding.controller_id):
            # A hosted box whose controller an operator's pause or an admin's
            # turn-off revoked: once that's lifted, a message
            # wakes the box, and it enrols again with a fresh one-time code as
            # a new controller with a new key, which takes over the agents. The
            # revoked controller stays revoked. Only that revoke counts
            # (`wake_lifted_machine`, security): anything else revoked stays
            # gone, and a block still in force refuses the wake.
            machine = await self._wake_lifted_box(binding.controller_id)
            if machine is not None and machine.admin_stopped:
                return _cloud_machine_admin_stopped_message(binding.controller_name)
            if (
                machine is None
                or not machine.starting
                or machine.state == "error"
                or machine.owner_stopped
            ):
                return _machine_removed_message(
                    binding.controller_name, owner, self._agent_settings_url()
                )
            return _waking_notice_once(
                self._cloud_waking_notices, meta, machine, binding.controller_name
            )
        if not controllers.is_live(self.agent.id):
            machine = await self._wake_cloud_machine(binding.controller_id)
            if machine is not None and machine.admin_stopped:
                return _cloud_machine_admin_stopped_message(binding.controller_name)
            if machine is None:
                # An agent on its owner's own machine: named as today.
                return _machine_offline_message(binding.controller_name, owner)
            if machine.state == "error":
                # A hosted box Switch can't reach: the agreed line, the same words the
                # owner's Console shows for `cant_reach`. A v1 machine keeps its
                # offline line.
                if not machine.box:
                    return _machine_offline_message(binding.controller_name, owner)
                return room_line(StopReason.CANT_REACH, owner)
            if machine.owner_stopped:
                return _cloud_machine_stopped_message(binding.controller_name, owner)
            return _waking_notice_once(
                self._cloud_waking_notices, meta, machine, binding.controller_name
            )
        return None

    async def _controller_host_failed_reply(
        self, session: AsyncSession, agent: Agent, meta: RoomMeta
    ) -> tuple[bool, str | None]:
        """For an agent run by a connected controller (one `_is_available`
        counts as live): whether its controller reports it gave up on the
        agent's host, and why it can't answer, which nothing else would tell
        the room. An agent waiting to be allowed on its machine is told once
        (`_waiting_to_be_allowed`), then nothing more is said for it."""
        binding = self._connections.controllers.binding(self.agent.id)
        if binding is None:
            return False, None
        failure = await self._agent_host_failure(binding.controller_id)
        if failure != NOT_ALLOWED_ON_DEVICE:
            _waiting_to_be_allowed.discard(self.agent.id)
        if failure is None:
            return False, None
        if failure == NOT_ALLOWED_ON_DEVICE:
            if self.agent.id in _waiting_to_be_allowed:
                return True, None
            if len(_waiting_to_be_allowed) >= _WAITING_TO_BE_ALLOWED_MAX:
                _waiting_to_be_allowed.clear()
            _waiting_to_be_allowed.add(self.agent.id)
        owner = await self.owner_handle_in(session, agent, meta.bridge_id)
        if failure == NOT_ALLOWED_ON_DEVICE:
            return True, _waiting_to_be_allowed_message(
                owner, binding.controller_name, self.agent.id
            )
        return True, _host_gave_up_message(owner, failure, self.agent.id)

    async def _agent_host_failure(self, controller_id: str) -> str | None:
        """Why this agent's controller last reported its agent host failed (the
        reported `reason`), or None while it reports it anything else, has not
        reported it, or could not be read. Reads only this agent's entry in
        its own controller's report."""
        try:
            async with (
                asyncio.timeout(5),
                tenant_session(self.session_factory, self.tenant_id) as session,
            ):
                controller = await session.get(AgentController, controller_id)
                entry = agent_status_entry(
                    controller.status if controller is not None else None,
                    self.agent.id,
                )
        except Exception:
            logger.warning(
                "Could not read the status of agent %s from controller %s",
                self.agent.id,
                controller_id,
                exc_info=True,
            )
            return None
        return host_failure_reason(entry)

    async def _wake_cloud_machine(self, controller_id: str) -> CloudMachineState | None:
        """Starts the Switch Cloud machine running `controller_id` if it is
        asleep, and says how it stands; None for a controller on no cloud
        machine, or when the machine could not be read."""
        try:
            async with (
                asyncio.timeout(5),
                tenant_session(self.session_factory, self.tenant_id) as session,
            ):
                machine = await wake_controller_machine(
                    session,
                    controller_id,
                    datetime.now(UTC),
                    "message",
                    self.agent.id,
                )
                state = None if machine is None else CloudMachineState.of(machine)
                await session.commit()
                return state
        except Exception:
            logger.warning(
                "Could not wake the cloud machine of controller %s",
                controller_id,
                exc_info=True,
            )
            return None

    async def _wake_lifted_box(self, controller_id: str) -> CloudMachineState | None:
        """`_wake_cloud_machine` for a revoked controller: the hosted box wakes
        only when a pause or turn-off revoked it and has been lifted
        (`wake_lifted_machine`); None otherwise."""
        try:
            async with (
                asyncio.timeout(5),
                tenant_session(self.session_factory, self.tenant_id) as session,
            ):
                machine = await wake_lifted_machine(
                    session, controller_id, datetime.now(UTC), self.agent.id
                )
                state = None if machine is None else CloudMachineState.of(machine)
                await session.commit()
                return state
        except Exception:
            logger.warning(
                "Could not wake the cloud machine of revoked controller %s",
                controller_id,
                exc_info=True,
            )
            return None

    async def owner_handle_in(
        self, session: AsyncSession, agent: Agent, bridge_id: str | None
    ) -> str | None:
        """The agent owner's account on the platform this room is bridged to,
        for @-mentioning them (CHOO-2137).

        Resolved from who owns the agent and which account that person has
        claimed on this bridge, rather than from a handle configured on the
        agent. A handle only means anything on one platform (the same person
        is one name on Slack and another on Telegram), so a single stored
        string was at best right in one room and inert everywhere else.

        None when the agent has no owner, the room has no bridge, or the owner
        has claimed nothing on it. That is a message with no mention, not a
        message withheld.
        """
        if agent.owner_id is None or bridge_id is None:
            return None
        claimed = await self._external_user_store.get_by_user(session, agent.owner_id)
        return claimed_handle(claimed, bridge_id)

    async def _unavailable_reply(
        self,
        session: AsyncSession,
        meta: RoomMeta,
        agent: Agent,
        asker_handle: str,
        other_room_names: list[str] | None = None,
        connected_not_live: bool = False,
    ) -> str:
        """Build the room-facing message for an addressed-but-offline agent.

        An auto_session agent with nowhere else to point the asker gets the
        owner-facing "I'm not online" reply: only its owner can act, so the
        message asks them and nobody else. A session_passive agent is never live
        in real time, so it gets `_passive_message`, which names its owner,
        rather than being told it has no session. A known agent that Switch
        Console starts or keeps live (auto_session, session_addressable)
        otherwise gets `_start_from_console_message`. Anything else falls back
        to the static `_UNAVAILABLE_MESSAGES` text keyed by connection_model:
        an always_on agent is down because its connector is, whatever spec it
        registered through, and starting a session would not fix that.
        `connected_not_live` selects the "bound here but not live" fallback, and
        a connection_model with no text of its own is treated as passive.

        `agent` is the row read for this routing, so option edits made through
        the gateway (e.g. `PATCH /agents/{id}/options`, `connection_model`)
        take effect on the next message.
        """
        connection_model = (agent.integration_profile or {}).get(
            "connection_model", "session_passive"
        )
        if connection_model == "session_passive":
            return _passive_message(
                await self.owner_handle_in(session, agent, meta.bridge_id),
                asker_handle,
            )
        # `other_room_names` outranks this: a live session in another room is
        # somewhere the asker can go right now, which beats asking the owner to
        # start something.
        if (
            connection_model == "auto_session"
            and not other_room_names
            and not connected_not_live
        ):
            return _offline_owner_message(
                await self.owner_handle_in(session, agent, meta.bridge_id),
                asker_handle,
            )
        spec_options = known_agent_for(agent)
        if spec_options is not None and connection_model in (
            "auto_session",
            "session_addressable",
        ):
            return _start_from_console_message(
                agent.name,
                meta.name,
                provider_with_flags(
                    spec_options[0].provider, self._feature_flags
                ).sign_in_command,
                await self.owner_handle_in(session, agent, meta.bridge_id),
                asker_handle,
                other_room_names,
                connected_not_live,
            )
        if connected_not_live:
            return _CONNECTED_NOT_LIVE_MESSAGE
        static = _UNAVAILABLE_MESSAGES.get(connection_model)
        if static is not None:
            return static
        return _passive_message(
            await self.owner_handle_in(session, agent, meta.bridge_id),
            asker_handle,
        )

    async def _is_available(
        self, session: AsyncSession, agent: Agent, room_id: str
    ) -> bool:
        """Return True if this agent has a live session for `room_id`.

        always_on agents heartbeat against `room_id=None`; session_addressable
        agents heartbeat against the specific room; session_passive agents
        have no heartbeat and are never considered live in real time. A
        controller-backed agent is available whenever it is connected, since
        where its sessions are is its controller's business.
        """
        connection_model = (agent.integration_profile or {}).get(
            "connection_model", "session_passive"
        )
        if connection_model == "session_passive":
            return False
        if self._connections.controllers.is_bound(self.agent.id):
            return self._connections.controllers.is_live(self.agent.id)
        # Union of the presence sources while every kind of client exists
        # (CHOO-1857 stage B): a client on the push transport keeps only a
        # connection, one still polling keeps only the heartbeat row, and a
        # session Switch has a record of is answered from that record.
        if connection_model == "always_on":
            if self._connections.is_live(self.agent.id):
                return True
        elif self.agent.id in agents_present_in(
            [self.agent.id], room_id, self._connections
        ):
            # A session in the room, or a claimed room slot no session of this
            # agent accounts for. Not mere coverage: an `all`-scope watcher
            # covering this room is not a session that can answer.
            return True

        heartbeat_room = None if connection_model == "always_on" else room_id
        live = await self._agent_session_store.get_live_agent_ids(
            session, [self.agent.id], heartbeat_room
        )
        return self.agent.id in live

    async def _is_direct_room(self, transport_room_id: str) -> bool:
        meta = await self._resolve_room_meta(transport_room_id)
        return meta is not None and meta.channel_type == "direct"

    # ── Mention detection ─────────────────────────────────────────────────────

    @staticmethod
    def _as_incoming(event: InboundMessage) -> IncomingMessage:
        """The parts of a bus event that addressing is decided from."""
        return IncomingMessage(
            sender=event.sender,
            body=getattr(event, "body", "") or "",
            formatted_body=getattr(event, "formatted_body", None),
            content=event.content,
        )

    def _addressed_without_lookup(
        self, event: InboundMessage, meta: RoomMeta
    ) -> bool | None:
        """The addressing answer that needs no database read, or None when the
        room's aliases and role leases have to be consulted.

        Most room chatter carries no `@` and is answered here, without asking
        the reads the router makes for the whole room.
        """
        return self._addressing.addressed_without_lookup(
            agent=self.agent,
            agent_user_id=self.transport_user_id,
            channel_type=meta.channel_type,
            agent_count=meta.agent_count,
            message=self._as_incoming(event),
        )

    async def _compute_addressed(
        self, session: AsyncSession, event: InboundMessage, meta: RoomMeta
    ) -> bool:
        return await self._addressing.addresses(
            session,
            agent=self.agent,
            agent_user_id=self.transport_user_id,
            room_id=meta.room_id,
            channel_type=meta.channel_type,
            message=self._as_incoming(event),
        )

    async def _addressing_allowed(
        self,
        session: AsyncSession,
        agent: Agent,
        sender_user_id: str,
        room_id: str,
        content: Mapping[str, object] | None = None,
    ) -> AddressingDecision:
        """Whether `sender_user_id` may address this agent in `room_id`, per the
        agent's scoped addressing policy.

        `agent` is the row read for this routing rather than an older copy:
        the policy is the thing being enforced, and enforcing a stale copy of
        it is the one way this check can be wrong in the dangerous direction.
        `content` is the event's content when there is one: a platform message
        says there whose authority it carries.
        """
        return await self._addressing.permitted(
            session,
            agent=agent,
            room_id=room_id,
            sender=sender_user_id,
            content=content,
        )

    async def _gate_addressed(
        self,
        session: AsyncSession,
        agent: Agent,
        event: InboundMessage,
        meta: RoomMeta,
    ) -> _GateOutcome:
        """Apply the scoped addressing policy to a message that tags this agent.

        When the sender is not permitted by the agent's policy, or the agent
        has reached a budget covering it, the message is demoted to unaddressed
        room chatter and the caller is handed a refusal to post (once, guarded
        by AUTO_REPLY_FLAG so two agents can't ping-pong). Zero cost for the
        common case: only messages that already tag this agent are ever
        checked, and open policies short-circuit.
        """
        # Paused, or turned off in this workspace: the message
        # isn't kept for later, and the room is told at most once an hour.
        blocked = await self._hosted_block(session, agent)
        if blocked is not None:
            if self._triggered_by_auto_reply(event) or not _hosted_block_notice_due(
                meta.room_id, blocked
            ):
                return _GateOutcome(addressed=False, refusal=None)
            owner = await self.owner_handle_in(session, agent, meta.bridge_id)
            return _GateOutcome(
                addressed=False, refusal=_hosted_block_message(blocked, owner)
            )
        decision = await self._addressing_allowed(
            session, agent, event.sender, meta.room_id, event.content
        )
        if decision.allowed:
            try:
                await self._budget_guard.require_within(
                    session,
                    tenant_id=self.tenant_id,
                    agent_id=agent.id,
                    room_id=meta.room_id,
                )
            except BudgetExceeded as exc:
                refusal = str(exc)
            else:
                return _GateOutcome(addressed=True, refusal=None)
        else:
            refusal = decision.refusal
        if self._triggered_by_auto_reply(event):
            return _GateOutcome(addressed=False, refusal=None)
        if refusal in (ADDRESSING_DENIED_MESSAGE, ADDRESSING_OWNER_ONLY_MESSAGE):
            owner = await self._owner_to_ask(session, agent, meta.bridge_id)
            if owner is not None:
                refusal = ask_owner_to_let_in(
                    refusal, owner, self._sender_handle(event)
                )
        return _GateOutcome(addressed=False, refusal=refusal)

    async def _owner_to_ask(
        self, session: AsyncSession, agent: Agent, bridge_id: str | None
    ) -> str | None:
        """The handle that names the agent's owner in this room: their account
        on the room's messaging app (`owner_handle_in`), or their Switch name
        in a room no messaging app carries. None where they have neither."""
        if bridge_id is not None:
            return await self.owner_handle_in(session, agent, bridge_id)
        if agent.owner_id is None:
            return None
        owner = await session.get(User, agent.owner_id)
        return None if owner is None else owner.name

    async def _hosted_block(self, session: AsyncSession, agent: Agent) -> str | None:
        """The pause or turn-off code blocking this agent, for an agent run on a Switch cloud
        box; None for any other agent, and when nothing blocks it. An agent on
        its owner's own computer is never affected by a hosted pause."""
        binding = self._connections.controllers.binding(self.agent.id)
        if binding is None:
            return None
        # Read without the machine lock: this runs for every addressed message.
        owner_id = await session.scalar(
            select(CloudMachine.owner_id)
            .join(MachineWorkspace, MachineWorkspace.machine_id == CloudMachine.id)
            .where(
                MachineWorkspace.tenant_id == self.tenant_id,
                MachineWorkspace.controller_id == binding.controller_id,
                CloudMachine.state != "deleted",
                # Box powers only: a v1 machine's agents are never blocked.
                CloudMachine.backend == "box",
            )
        )
        if owner_id is None:
            return None
        blocked = await block_reason_in(session, owner_id, self.tenant_id)
        return None if blocked is None else blocked.value

    @staticmethod
    def _triggered_by_auto_reply(event: InboundMessage) -> bool:
        return bool(event.content.get(AUTO_REPLY_FLAG))

    def _report_addressed(
        self,
        meta: RoomMeta,
        event: InboundMessage,
        *,
        agent_live: bool,
        has_attachment: bool,
        asked: Attribution,
    ) -> None:
        """Count a message this agent was asked to act on, as whoever's work
        wrote it (`asked`, read while it was being written).

        Every message let through the addressing policy and budget, whether or
        not the agent could take it, so an offline or stopped agent is still
        asked. `agent_live` is the agent having a live session for the room.
        Not an auto-reply: Switch's notice that another agent is offline or
        refused is not someone asking this one for something. Not the files of
        a multi-file post delivered without its first part, which happens when
        a post is decided incomplete and the rest arrives later: the post is
        counted with its first part, as the transport counts it, so it is one
        request however it is split.

        Guarded like the transport's observer call, and counted the same way:
        this runs after the message has committed, and a telemetry bug must
        not cost the agent the replies that follow it.
        """
        if self._triggered_by_auto_reply(event):
            return
        group = parse_attachment_group(event.content)
        if group is not None and group[1] != 0:
            return
        try:
            self._message_telemetry.agent_addressed(
                tenant_id=self.tenant_id,
                room_id=meta.room_id,
                agent_client_id=self.agent.client_id,
                sender_transport_user_id=event.sender,
                from_platform=PLATFORM_MARKER in event.content,
                from_app=event.content.get(SENDER_IS_APP_MARKER) is True,
                agent_metadata=self.agent.metadata_,
                agent_live=agent_live,
                has_attachment=has_attachment,
                attribution=asked,
            )
        except Exception:
            metrics().increment(OBSERVER_FAILURES, {"actor": "agent"})
            if (failures := _report_failures.note()) is not None:
                logger.error(
                    "Could not report a message addressed to agent %s; it is "
                    "still delivered. %d failure(s) since the last error.",
                    self.agent.name,
                    failures,
                    exc_info=True,
                )

    async def _post_auto_reply(
        self,
        transport_room_id: str,
        event: InboundMessage,
        msg: str,
        thread_root_id: str | None,
    ) -> None:
        """Post a reply addressed at the sender and flagged as an auto-reply, so
        another offline agent it tags does not answer it in turn."""
        handle = self._sender_handle(event)
        already_tagged = _mention_regex(handle).search(msg) is not None
        await self.actor.send_message(
            transport_room_id,
            msg if already_tagged else f"@{handle} {msg}",
            format="markdown",
            mentions=[event.sender],
            thread_root_id=thread_root_id,
            extra_content={AUTO_REPLY_FLAG: True},
            metered=False,
        )

    def _args_tag_my_name(self, text: str) -> bool:
        """True when `text` contains our own `@name` at a full-token boundary
        (so a name that is a prefix of a longer one is not falsely matched)."""
        return (
            _mention_regex(self.agent.name).search(_mentionable_text(text)) is not None
        )

    async def _text_tags_my_alias(
        self, session: AsyncSession, text: str, room_id: str
    ) -> bool:
        return await self._addressing.mentions_alias(
            session,
            agent=self.agent,
            room_id=room_id,
            message=IncomingMessage(sender="", body=text),
        )

    async def _text_tags_my_role(
        self, session: AsyncSession, text: str, room_id: str
    ) -> bool:
        return await self._addressing.mentions_role(
            session,
            agent=self.agent,
            room_id=room_id,
            message=IncomingMessage(sender="", body=text),
        )

    async def _switch_notice(self, session: AsyncSession) -> str | None:
        """What Switch has to tell the agent before its next message: that
        its template has a revision it was not brought fully up to
        (`management/template_updates.py`). Told with every message until the
        agent reads how it differs (`get_template_status`)."""
        return await self._notices.switch_notice(session, self.agent.id)

    async def _message_switch_notice(
        self, session: AsyncSession, *, thread_id: str | None
    ) -> str | None:
        """Combine template revision notice with any cross-room reply notice."""
        base = await self._switch_notice(session)
        cross = await self._notices.cross_room_reply_notice(
            session, self.agent.id, thread_id
        )
        parts = [p for p in (base, cross) if p]
        return "\n".join(parts) if parts else None

    def _mid_turn_delivery(self) -> Literal["steer", "queue"]:
        """The agent's setting for messages sent while it works, sent with
        every message so a change applies to the next one."""
        return "queue" if self.agent.mid_turn_delivery == "queue" else "steer"

    async def _sender_role(
        self, session: AsyncSession, sender: str, content: Mapping[str, object]
    ) -> str | None:
        """The sending person's role in this workspace, read as the message
        arrives: "admin" or "member". None for an agent, the
        platform, or a person no Switch user has claimed.

        Read fresh for every message, so an agent can rely on it over what it
        was told earlier: a role can change between two messages.
        """
        principal = await self._addressing.resolve_sender(session, sender, content)
        if principal is None or principal.kind != "user" or not principal.user_ids:
            return None
        tenant_id = self.tenant_id
        roles = set(
            await session.scalars(
                select(TenantMember.role).where(
                    TenantMember.tenant_id == tenant_id,
                    TenantMember.user_id.in_(principal.user_ids),
                )
            )
        )
        for role in TENANT_ADMIN_ROLES:
            if role in roles:
                return role
        # An organization's admin administers the workspace without a
        # membership row, and is told to agents as an admin, as the workspace's
        # own pages show them.
        for user_id in principal.user_ids:
            if await session.scalar(select(organization_admin_of(tenant_id, user_id))):
                return ORGANIZATION_ADMIN_TENANT_ROLE
        return "member" if "member" in roles else None

    def _sender_handle(self, event: InboundMessage) -> str:
        """The @-handle to tag the message sender with.

        Prefers the bridge-provided `sender_name` (the external username, which
        the collaboration bridge rewrites into a real @mention on Slack /
        Mattermost); falls back to the participant id's localpart for a client with no
        bridge-provided name (paired with `mentions=[event.sender]` so the
        mention renders as a pill).
        """
        content = event.content
        person = platform_on_behalf_of(content)
        if person is not None:
            return person.name
        name = content.get("sender_name")
        if name:
            return str(name)
        return str(event.sender).split(":")[0].lstrip("@")

    def _is_mentioned(self, event: InboundMessage) -> bool:
        return self._addressing.mentions_name(
            agent=self.agent,
            agent_user_id=self.transport_user_id,
            message=self._as_incoming(event),
        )

    def _strip_mention(self, text: str) -> str:
        pattern = re.compile(
            _mention_pattern(self.agent.name) + ":?",
            re.IGNORECASE,
        )
        return pattern.sub("", text).strip()


def opening_message_for(meta: RoomMeta, agent_id: str) -> str | None:
    """The words the room opened with in this agent's name (its chat's
    welcome), for the agent to be told what it said; None when there are none."""
    written = meta.agent_greeting
    if written is None or written.get("agent_id") != agent_id:
        return None
    return written.get("body")


_FOLLOW_UPS: dict[ConversationRoute, FollowUp] = {
    ConversationRoute.THREAD_FOLLOW_UP: "thread_follow_up",
    ConversationRoute.CHANNEL_FOLLOW_UP: "channel_follow_up",
    ConversationRoute.MAIN_AGENT: "main_agent",
    ConversationRoute.ONE_TO_ONE: "one_to_one",
}


def _reply_threads(event: InboundMessage) -> tuple[str | None, str | None]:
    """The thread the agent sees `event` in, and the one its replies and
    notices about it go to: a threaded kickoff that wants its work in the
    channel is seen as top-level, so both go there."""
    if platform_replies_in_channel(event.content):
        return None, None
    thread_id = event.thread_root_id
    return thread_id, thread_id if thread_id is not None else event.event_id


def _follow_up(decision: ConversationDecision) -> FollowUp:
    """The rule a follow-up was delivered by, as the agent's event names it."""
    if decision.route is None:
        raise ValueError(f"No rule delivered this follow-up: {decision.reason}")
    return _FOLLOW_UPS[decision.route]


def _message_own_event(
    meta: RoomMeta,
    event: InboundMessage,
    thread_id: str | None,
    agent_id: str,
    sender_role: str | None,
    switch_notice: str | None,
    *,
    mid_turn_delivery: Literal["steer", "queue"],
    routed_reason: Literal["decided", "fallback"] | None,
    follow_up: FollowUp | None,
) -> Callable[[InboundEvent], OwnEvent]:
    """How an agent's own event for a message is built once the message is
    written. `routed_reason` marks a message Switch routed to the agent after
    it tagged nobody (`delivery/decision.py`), and `follow_up` one that
    following the conversation delivered (`delivery/conversation.py`)."""
    sender_name = event.sender_name
    if not sender_name:
        sender_name = event.sender
        logger.error(
            "Message received without sender name, using the sender id: %s",
            sender_name,
        )

    def own_event(row: InboundEvent) -> OwnEvent:
        assert isinstance(row, InboundMessage)
        agent_event = message_event(
            room_id=meta.room_id,
            bridge_id=meta.bridge_id,
            channel_type=meta.channel_type,
            event=row,
            addressed=True,
            sender_name=sender_name,
            body=row.body,
            thread_id=thread_id,
            opening_message=opening_message_for(meta, agent_id),
            sender_role=sender_role,
            platform=meta.platform,
            mid_turn_delivery=mid_turn_delivery,
            switch_notice=switch_notice,
            routed_reason=routed_reason,
            follow_up=follow_up,
        )
        # Serialising runs once per agent per message, so only when it will
        # be seen.
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("Enqueuing event %s", agent_event.model_dump_json(indent=2))
        return OwnEvent(agent_event, room_seq=row.seq, message_key=row.event_id)

    return own_event


def context_own_event(meta: RoomMeta) -> Callable[[InboundEvent], OwnEvent]:
    """How the own event that passes a message to an agent as context, while
    it works in the room (`MessagePayload.context`), is built once the
    message is written.

    It stores no message key. The key names a message the agent was given,
    which an unread count and a reader of the room's conversation leave out;
    this one still counts as unread, and a reader of the conversation is
    handed it from there (`event_buffer._without_context`).
    """

    def own_event(row: InboundEvent) -> OwnEvent:
        assert isinstance(row, InboundMessage)
        agent_event = message_event(
            room_id=meta.room_id,
            bridge_id=meta.bridge_id,
            channel_type=meta.channel_type,
            event=row,
            addressed=False,
            sender_name=row.sender_name or row.sender,
            body=row.body,
            thread_id=row.thread_root_id,
            platform=meta.platform,
            context=True,
        )
        return OwnEvent(agent_event, room_seq=row.seq, message_key=None)

    return own_event


def file_index(part: InboundMedia) -> int:
    """A file's place in its post: its group index, or 0 for a lone file."""
    group = parse_attachment_group(part.content)
    return group[1] if group is not None else 0


def first_file(parts: list[InboundMedia]) -> InboundMedia | None:
    """The file a post is anchored on, index 0, when it is among `parts`."""
    return next((part for part in parts if file_index(part) == 0), None)


def post_anchor(parts: list[InboundMedia], lead: InboundMedia) -> InboundMedia:
    """The file a post's text, thread and time are taken from: its first
    file, or `lead` when the first is missing."""
    return first_file(parts) or lead


def caption_of(file: InboundMedia) -> str:
    """The text the sender wrote with a file, or empty when there is none.

    Without a caption a file's body is its filename (`media_content`); with
    one, the body is the caption and the filename is carried apart.
    """
    return (file.body or "") if "filename" in file.content else ""


def command_event(row: InboundCustomEvent) -> CommandEvent:
    """A command as the row it was written in reads, with the ids the row
    alone knows filled in.

    Command results reply into the command's thread. When the command was
    typed inside an existing thread the bridge relates it to that thread's
    root; that root is used so the result stays in the thread. Otherwise the
    command itself roots the thread and its own event id is used. The command
    keeps its own id as well, so two commands in one thread are distinct.
    """
    command = CommandEvent(**row.content)
    command.message_id = row.event_id
    command.thread_id = row.thread_root_id or row.event_id
    command.room_seq = row.seq
    command.source_event_id = row.event_id
    return command


async def _note_addressed(recipient: AgentRecipient, event: InboundMessage) -> None:
    """Tell hosted agents the agent was asked something, for the first reply
    of a box start (`cloud_controllers.agent_addressed`). Not an auto-reply,
    as `_report_addressed` counts."""
    if not recipient._triggered_by_auto_reply(event):
        await agent_addressed(
            recipient.tenant_id, recipient.agent.id, datetime.now(UTC)
        )
