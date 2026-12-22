"""Deciding, as a room row is written, which agents it is for.

Every row written to a room goes through `MessageRouter.store`, in the
transaction that writes it: a message, a file, a command, an arrival. The router decides, for every agent member of the room, whether the
row is one of that agent's own events (`delivery/recipient.py` holds the
rules), and stores those events (`agent_events`) in the same transaction.
What the decisions leave to say in the room (a refusal, an offline notice, a
greeting, a command's answer) is posted once the transaction has committed,
by the process that wrote the row.

It replaced an agent consumer per agent in every process, each woken for
every row of its rooms to ask "is this for me?" and to store its answer in a
transaction of its own. Three things are better for it:

- **Atomic.** A row and the own events decided for it commit together or not
  at all. A consumer's place in a room lived in memory, so a process that
  stopped between storing a row and deciding it lost the row for the agent:
  a consumer started afterwards read each room from its head.
- **Cheaper.** One row woke agents times processes consumers, each with its
  own session; the router decides once, in the writer's session, with the
  reads every agent would have made asked once for the whole room
  (`RoomReads`).
- **Nothing to wait for.** A reader of a room's conversation used to hold back
  each new row for two seconds, so the consumer could decide first whether it
  was an own event. A row is decided by the time anything can read it now.

How the transaction runs, and why in this order:

1. Reads first, before the room's lock: the room, its agent members and
   whatever the decisions ask (aliases, role leases, the sender, budgets).
   `MessageStore.create` takes the room's advisory lock to number the row,
   and writers to one room wait on each other while it is held, so only
   inserts happen inside it.
2. The row is inserted and numbered (`MessageStore.create`, called from here
   and nowhere else; a test holds the code to that). An agent whose arrival
   committed between the reads and the lock comes before the row in the
   room, so the members are checked once more and, if one joined, the row is
   decided again from the members as they are.
3. The own events are inserted, one savepoint per agent, in the order of the
   agents' ids. Each claims the agent's next number from its row in
   `agent_event_heads`, which stays locked to commit, so an agent's events are
   numbered in commit order; a fixed order means two rows for the same two
   agents cannot each hold one agent's row and wait for the other's. A
   failure for one agent is logged and counted, and the row still commits.

Multi-file posts are written one file per row and are decided once, as a
whole: when the file that completes the post is written, or, when the rest
never comes, by a sweep every process runs once `ATTACHMENT_GROUP_TIMEOUT_SECONDS`
have passed since the first file (`PendingAttachmentGroup`, `flush_due_groups`).

During a rolling deploy a process still on the release before this one writes
rows without deciding them, and its agent consumers decide them a moment
later. The rows this release writes are decided here and once more by those
consumers, which find the events already stored (`uq_agent_events_source`)
but post their replies a second time until the old processes are gone.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from sqlalchemy import (
    Row,
    and_,
    bindparam,
    delete,
    func,
    literal,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError

from switch_core.attachments import ATTACHMENT_GROUP_KEY, parse_attachment_group
from switch_core.bridges.agent.protocol.event_buffer import OwnEventToStore
from switch_core.budgets import BudgetGuard
from switch_core.clients.actor import AgentActor, ClientConfig, SystemActor
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    PLATFORM_MARKER,
    SAID_FOR_AGENT_FLAG,
)
from switch_core.clients.mention_warnings import MentionWarnings, unmatched_mentions
from switch_core.clients.room_meta import RoomMeta
from switch_core.db.agent_event_notify_ddl import (
    AGENT_EVENT_CHANNEL,
    agent_event_announcement,
)
from switch_core.db.models import (
    Agent,
    AgentConnectionRecord,
    AgentRoomRead,
    AgentSessionActivityItem,
    Client,
    ClientRoom,
    CollaborationBridge,
    DecisionSettings,
    Message,
    PendingAttachmentGroup,
    RoleLease,
    Room,
    SwitchCoreProcess,
    room_agents,
)
from switch_core.db.notify_ddl import MESSAGE_CHANNEL, message_announcement
from switch_core.db.raw import RawStatement
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.pending_decision_store import Pending, PendingDecisionStore
from switch_core.db.stores.room_store import auto_route_fallback_in
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.db.stores.template_install_store import TemplateInstallStore
from switch_core.decision.client import Decided, Failed, Unavailable
from switch_core.decision.routing import (
    ResolvedRouting,
    RoutingMode,
    parse_default,
    resolve_choice,
    room_routing_in,
)
from switch_core.decision.untagged import UntaggedOutcome, count_untagged
from switch_core.delivery.addressing import AddressingResolver, SenderPrincipal
from switch_core.delivery.conversation import (
    ConversationMessage,
    ConversationRoute,
    ConversationRules,
    RoomConversation,
    UntaggedReach,
    is_small_talk,
    may_follow,
)
from switch_core.delivery.decision import (
    DECISION_NOTICE,
    DECISION_NOTICE_EVERY_SECONDS,
    decision_request,
)
from switch_core.delivery.fan_out import (
    AgentTurnsHeld,
    FanOutLimits,
    TooManyAddressed,
    agent_turns_reached,
)
from switch_core.delivery.media_limits import MediaLimits
from switch_core.delivery.recipient import (
    NOTHING,
    AgentRecipient,
    Delivery,
    RecipientServices,
    RoomMember,
    caption_of,
    command_event,
    context_own_event,
    file_index,
    post_anchor,
)
from switch_core.delivery.send_ceilings import SendCeilings
from switch_core.delivery.send_limits import SendLimits
from switch_core.logging_context import STRUCTURED_FIELDS, StructuredValue, log_context
from switch_core.messaging_platforms import display_name as platform_name
from switch_core.messaging_platforms import threads_share_context
from switch_core.observability.catalogue import (
    DECISION_NOTICES,
    DECISION_SETTLED,
    DECISION_WAIT,
    ROUTING_FAILURES,
)
from switch_core.observability.metrics import metrics
from switch_core.process_lease import LEASE_TTL
from switch_core.room_read_only import (
    SYSTEM_CLIENT_TYPE,
    ReadOnlyState,
    RoomReadOnly,
    needs_sender_check,
    read_only_state,
    written_regardless,
)
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.tenant_context import tenant_scope
from switch_core.transport.content import CROSS_ROOM_POST_KEY
from switch_core.transport.stored import to_inbound
from switch_core.transport.types import (
    InboundCustomEvent,
    InboundEvent,
    InboundMedia,
    InboundMembership,
    InboundMessage,
    RoomRef,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.clients.actor import Actor
    from switch_core.db.models import MessageAttachment
    from switch_core.db.stores.budget_store import BudgetStanding, BudgetStore
    from switch_core.db.stores.client_store import ClientStore
    from switch_core.db.stores.message_store import MessageStore
    from switch_core.decision.client import DynamicDecisionClient
    from switch_core.decision.gate import DecisionGate
    from switch_core.transport.port import MessageTransport

logger = logging.getLogger(__name__)

# How long a multi-file post waits for the rest of its files before it is
# decided with the files that did arrive, flagged as incomplete. A post's files
# normally arrive within milliseconds (one sender, back to back); this is a
# safety net so a broken batch surfaces rather than being held indefinitely.
# Counted from the post's first file and never extended by a later one.
ATTACHMENT_GROUP_TIMEOUT_SECONDS = 5.0

# How often every process looks for posts whose wait is over. The process
# that wrote a post's first file also sets a timer for its deadline; this is
# what decides a post whose writer has stopped since.
GROUP_SWEEP_SECONDS = 5.0

# The most agents one query of the agent-room re-check names, well under the
# driver's limit on parameters in one statement.
RECHECK_AGENTS_PER_QUERY = 1000

# How often every process looks for messages waiting for a decision, for one
# whose process stopped before deciding it. The process that wrote a message
# starts deciding it as soon as the message commits.
DECISION_SWEEP_SECONDS = 5.0

# The most rooms one pass decides at once, one message each.
_DECISION_BATCH = 20

# The most messages this process decides side by side, every tenant's
# together, while a room is read or a message settled: each holds a database
# session then. The decision service is asked outside it.
DECISIONS_AT_ONCE = 8

# A person's untagged message a conversation rule delivered, as
# `switch.decision.untagged` counts it.
_ROUTE_OUTCOMES: dict[ConversationRoute, UntaggedOutcome] = {
    ConversationRoute.THREAD_FOLLOW_UP: "follow_up",
    ConversationRoute.CHANNEL_FOLLOW_UP: "follow_up",
    ConversationRoute.ONE_TO_ONE: "one_to_one",
    ConversationRoute.MAIN_AGENT: "one_agent",
}


async def sweep_pending_decisions(
    tenant_ids: list[str],
    decide: Callable[[str], Awaitable[int]],
    concurrency: int,
) -> None:
    """Decide the waiting messages of each of `tenant_ids`, at most
    `concurrency` tenants at a time, so a tenant with a slow or failing
    backend holds up one slot rather than every tenant after it. A tenant
    that fails is logged and leaves the others to finish."""
    gate = asyncio.Semaphore(concurrency)

    async def one(tenant_id: str) -> None:
        async with gate:
            try:
                await decide(tenant_id)
            except Exception:
                logger.exception("Decision sweep failed for tenant %s", tenant_id)

    await asyncio.gather(*(one(tenant_id) for tenant_id in tenant_ids))


# The one custom event an agent can be part of. The rest (reports,
# observations) are the platform's own bookkeeping and are nobody's own event.
_COMMAND_EVENT = "com.switch.command"


_INSTALLS = TemplateInstallStore()


# How an undecided message ended: the `outcome` of its decision record and of
# `switch.decision.settled`. `unavailable` is a message nobody was asked about
# (auto-route turned off, the room or message gone, no agent allowed to answer,
# no backend any more); `settled_elsewhere` one another process settled after
# this one's claim lapsed.
SettledOutcome = Literal[
    "delivered",
    "nobody_chosen",
    "nobody_failed",
    "triage",
    "dropped_not_member",
    "dropped_not_allowed",
    "expired",
    "settled_elsewhere",
    "unavailable",
]


@dataclass(frozen=True)
class AskedBackend:
    """What one undecided message's backend was asked and answered, for the
    message's decision record: how many candidates, how many files the
    message carried, and how many of the context's messages carried any."""

    candidates: int
    outcome: Decided | Failed
    attachments: int
    attachments_in_context: int


def decision_record_fields(
    pending: Pending,
    *,
    outcome: SettledOutcome,
    reason: str | None,
    decision_id: str | None,
    asked: AskedBackend | None,
    agent: str | None,
) -> dict[str, StructuredValue]:
    """The fields of one message's decision record. Names and numbers only:
    the message's text, the room's instructions and any key never reach it."""
    fields: dict[str, StructuredValue] = {
        "decision_id": decision_id,
        "message_key": pending.message_key,
        "outcome": outcome,
        "choice": agent,
        "reason": reason,
        "wait_ms": round(pending.waited_seconds() * 1000),
    }
    if asked is None:
        return fields
    result = asked.outcome
    answer = result.answer
    fields.update(
        backend=result.backend,
        candidates=asked.candidates,
        attachments=asked.attachments,
        attachments_in_context=asked.attachments_in_context,
        latency_ms=result.latency_ms,
        failure=result.reason if isinstance(result, Failed) else None,
        error_kind=result.error_kind if isinstance(result, Failed) else None,
    )
    if answer is not None:
        fields.update(
            model=answer.model,
            answered_by=answer.backend,
            model_choice=(answer.model_choice or "")[:60] or None,
            confidence=answer.confidence,
            threshold=answer.threshold,
            model_ms=answer.latency_ms,
        )
    return fields


def _settled_outcome(
    *,
    reason: Literal["decided", "fallback"],
    asked: AskedBackend,
    picked: bool,
    chosen: AgentRecipient | None,
    delivery: Delivery | None,
    stored: bool,
) -> tuple[SettledOutcome, str | None]:
    """How a decided message ended, and why when it reached nobody."""
    failure = asked.outcome.reason if isinstance(asked.outcome, Failed) else None
    if not picked:
        if reason == "decided":
            return "nobody_chosen", "the decision service picked nobody"
        return (
            "nobody_failed",
            f"the decision service failed ({failure}) and the room has no triage agent",
        )
    if chosen is None:
        return "dropped_not_member", "the agent is not in the room"
    assert delivery is not None
    if delivery.own_event is None:
        return (
            "dropped_not_allowed",
            "the sender may not instruct this agent, or it is over budget",
        )
    if not stored:
        return "dropped_not_member", "the agent left the room before it was stored"
    if reason == "fallback":
        return "triage", f"the decision service failed ({failure})"
    return "delivered", None


def decision_lease_seconds(timeout_seconds: float) -> float:
    """How long a worker's claim on a pending decision lasts: the decision
    call's timeout plus a margin for the delivery that follows it."""
    return timeout_seconds + 10


class RoomReads:
    """What deciding one row reads about its room, read once and shared by
    every agent the row is decided for.

    The room and its agent members are read up front. Everything else is
    read the first time an agent's decision asks and kept for the others:
    the role each agent live-holds here, who the sender is, the tenant's
    budgets, who a member is by the id they post under. The rules ask the
    same questions they always did (`AddressingResolver`, `BudgetGuard`);
    this only answers them for a whole room at once, so what a row costs in
    reads does not grow with the number of agents in the room.
    """

    def __init__(
        self,
        *,
        services: RecipientServices,
        client_store: ClientStore,
        budget_store: BudgetStore,
        tenant_id: str,
        room_id: str,
        transport_room_id: str,
        meta: RoomMeta,
        group_id: str | None,
        members: list[RoomMember],
        read_only: ReadOnlyState | None,
        agent_turns: int,
        working: frozenset[str],
    ) -> None:
        self.tenant_id = tenant_id
        self.room_id = room_id
        self.transport_room_id = transport_room_id
        self.meta = meta
        self.group_id = group_id
        self.members = members
        # Whether the room is frozen or archived (`room_read_only.py`).
        self.read_only = read_only
        # Messages in a row in which an agent named an agent (`Room.agent_turns`).
        self.agent_turns = agent_turns
        # The agents with a turn running in the room, read only in a room
        # whose people read its threads as one conversation: each is passed
        # what the room says while it works (`_context_deliveries`).
        self.working = working
        self._services = services
        self._client_store = client_store
        self._budget_store = budget_store
        self._roles: dict[str, str] | None = None
        self._senders: dict[tuple[str, str], SenderPrincipal | None] = {}
        self._claims: dict[str, list[str]] = {}
        self._standings: list[BudgetStanding] | None = None
        self._clients: dict[str, Client | None] = {}
        self._notices: dict[str, str] | None = None
        self._cross_room_notices: dict[str | None, dict[str, str]] = {}
        self.addressing = _RoomAddressing(
            self, services=services, client_store=client_store
        )
        self.budget_guard = BudgetGuard(_RoomBudgets(self))

    @classmethod
    async def load(
        cls,
        session: AsyncSession,
        *,
        services: RecipientServices,
        client_store: ClientStore,
        budget_store: BudgetStore,
        tenant_id: str,
        room_id: str,
    ) -> RoomReads | None:
        """The room and its agent members, or None when the room is gone.

        A member is one whose membership has committed by the time this
        reads it. Its arrival was written under the room's lock and committed
        with the membership, so it comes before the row being decided in the
        room's order, whatever the clocks of the two transactions say.
        """
        found = (
            await session.execute(
                select(
                    Room,
                    CollaborationBridge.agent_greetings_enabled,
                    CollaborationBridge.type,
                    select(func.count())
                    .where(room_agents.c.room_id == Room.id)
                    .scalar_subquery(),
                    select(DecisionSettings.default_routing)
                    .where(DecisionSettings.tenant_id == Room.tenant_id)
                    .scalar_subquery(),
                )
                .outerjoin(
                    CollaborationBridge,
                    and_(
                        CollaborationBridge.tenant_id == Room.tenant_id,
                        CollaborationBridge.id == Room.bridge_id,
                    ),
                )
                .where(Room.id == room_id)
            )
        ).first()
        if found is None:
            return None
        room, greetings, bridge_type, agent_count, workspace_default_routing = found
        shares_context = bridge_type is not None and threads_share_context(bridge_type)
        rows = (
            await session.execute(
                select(
                    Agent,
                    Client.id,
                    Client.transport_user_id,
                    Client.display_name,
                    room_agents.c.alias,
                    room_agents.c.receives_join_events,
                    ClientRoom.joined_at,
                )
                .select_from(ClientRoom)
                .join(Client, Client.id == ClientRoom.client_id)
                .join(Agent, Agent.client_id == Client.id)
                .outerjoin(
                    room_agents,
                    and_(
                        room_agents.c.room_id == ClientRoom.room_id,
                        room_agents.c.agent_id == Agent.id,
                    ),
                )
                .where(ClientRoom.room_id == room_id)
            )
        ).all()
        members = [
            RoomMember(
                agent=agent,
                client_id=client_id,
                transport_user_id=transport_user_id,
                display_name=display_name,
                alias=alias,
                listening=bool(listening),
                joined_at=joined_at,
            )
            for (
                agent,
                client_id,
                transport_user_id,
                display_name,
                alias,
                listening,
                joined_at,
            ) in rows
        ]
        working: frozenset[str] = frozenset()
        if shares_context and members:
            # Matched by the partial index on running turns, so the turn's
            # kind and status are written into the statement, not bound.
            working = frozenset(
                (
                    await session.scalars(
                        select(AgentSessionActivityItem.agent_id)
                        .distinct()
                        .where(
                            AgentSessionActivityItem.room_id == room_id,
                            AgentSessionActivityItem.item_id
                            == literal_column(f"'{TURN_ITEM_ID}'"),
                            AgentSessionActivityItem.status
                            == literal_column("'running'"),
                        )
                    )
                ).all()
            )
        return cls(
            services=services,
            client_store=client_store,
            budget_store=budget_store,
            tenant_id=tenant_id,
            room_id=room.id,
            transport_room_id=room.transport_room_id,
            meta=RoomMeta(
                room_id=room.id,
                name=room.name,
                bridge_id=room.bridge_id,
                agent_greetings_enabled=True if greetings is None else greetings,
                channel_type=room.channel_type,
                platform=None if bridge_type is None else platform_name(bridge_type),
                threads_share_context=shares_context,
                agent_count=agent_count,
                routing_choice=room_routing_in(room.metadata_),
                workspace_default_routing=parse_default(workspace_default_routing),
                auto_route_fallback_agent_id=auto_route_fallback_in(room.metadata_),
                agent_greeting=(room.metadata_ or {}).get("agent_greeting"),
                console_chat="chat_operation_id" in (room.metadata_ or {}),
            ),
            group_id=room.group_id,
            members=sorted(members, key=lambda member: member.agent.id),
            read_only=read_only_state(room),
            agent_turns=room.agent_turns,
            working=working,
        )

    def member(self, client_id: str | None) -> RoomMember | None:
        """The agent member posting as `client_id`, if it is one."""
        return next(
            (member for member in self.members if member.client_id == client_id),
            None,
        )

    def alias_of(self, agent_id: str) -> str | None:
        return next(
            (m.alias for m in self.members if m.agent.id == agent_id),
            None,
        )

    async def role_names(self, session: AsyncSession) -> dict[str, str]:
        """The role each agent live-holds in the room, by agent id.

        A seat taken over a connection is held while that connection is
        live. This process's memory knows its own connections, but its copy
        of another process's can be missing or late, and a message decided
        without a live holder is never decided again. So the connections
        recorded as holding a seat here are read as well: one counts while
        its row is open and the process named on it holds its lease.
        """
        if self._roles is None:
            live = self._services.connections.live_connection_ids()
            live |= set(
                (
                    await session.scalars(
                        select(AgentConnectionRecord.id).where(
                            AgentConnectionRecord.id.in_(
                                select(RoleLease.transport_session_id).where(
                                    RoleLease.room_id == self.room_id
                                )
                            ),
                            AgentConnectionRecord.closed_at.is_(None),
                            select(SwitchCoreProcess.id)
                            .where(
                                SwitchCoreProcess.id
                                == AgentConnectionRecord.process_id,
                                SwitchCoreProcess.stopped_at.is_(None),
                                SwitchCoreProcess.beat_at
                                > func.now() - literal(LEASE_TTL),
                            )
                            .exists(),
                        )
                    )
                ).all()
            )
            self._roles = await self._services.room_role_store.room_role_names(
                session, self.room_id, live
            )
        return self._roles

    async def sender(
        self,
        transport_user_id: str,
        content: Mapping[str, object] | None,
        resolve: Callable[[], Awaitable[SenderPrincipal | None]],
    ) -> SenderPrincipal | None:
        # Keyed on the platform marker as well as the sender: an admin client's
        # message speaks for whoever its marker names.
        marker = repr((content or {}).get(PLATFORM_MARKER))
        key = (transport_user_id, marker)
        if key not in self._senders:
            self._senders[key] = await resolve()
        return self._senders[key]

    async def claimed_accounts(
        self, user_id: str, read: Callable[[], Awaitable[list[str]]]
    ) -> list[str]:
        if user_id not in self._claims:
            self._claims[user_id] = await read()
        return self._claims[user_id]

    async def standings(self, session: AsyncSession) -> list[BudgetStanding]:
        if self._standings is None:
            self._standings = await self._budget_store.standings(
                session, tenant_id=self.tenant_id, agent_id=None
            )
        return self._standings

    async def switch_notice(self, session: AsyncSession, agent_id: str) -> str | None:
        """What Switch has to tell an agent before its next message (see
        `TemplateInstallResource.notice`), read for every agent member at once."""
        if self._notices is None:
            self._notices = await _INSTALLS.notices_for_agents(
                session, [member.agent.id for member in self.members]
            )
        return self._notices.get(agent_id)

    async def cross_room_reply_notice(
        self, session: AsyncSession, agent_id: str, thread_id: str | None
    ) -> str | None:
        """Batched across all agent members of this room in one LATERAL query
        (plus a membership check only for agents whose latest unread message
        carries the cross-room marker). Returns a trusted Switch notice when
        `agent_id`'s latest own message in `thread_id` (or top-level) after
        its unread floor was posted from outside this room."""
        if thread_id not in self._cross_room_notices:
            self._cross_room_notices[thread_id] = await self._load_cross_room_notices(
                session, thread_id
            )
        return self._cross_room_notices[thread_id].get(agent_id)

    async def _load_cross_room_notices(
        self, session: AsyncSession, thread_id: str | None
    ) -> dict[str, str]:
        if not self.members:
            return {}
        member_by_sender = {m.transport_user_id: m for m in self.members}
        agent_ids = [m.agent.id for m in self.members]
        caught_up_rows = (
            await session.execute(
                select(AgentRoomRead.agent_id, AgentRoomRead.caught_up_seq).where(
                    AgentRoomRead.tenant_id == self.tenant_id,
                    AgentRoomRead.room_id == self.room_id,
                    AgentRoomRead.agent_id.in_(agent_ids),
                )
            )
        ).all()
        caught_up = {aid: int(seq) for aid, seq in caught_up_rows}

        window_start = await self._services.event_buffer.room_window_start_in(
            session, self.tenant_id, self.room_id
        )
        floors = {aid: max(caught_up.get(aid, 0), window_start) for aid in agent_ids}

        sender_ids = list(member_by_sender)
        sender_floors = [floors[member_by_sender[s].agent.id] for s in sender_ids]
        if thread_id is not None:
            thread_sql = (
                "(m.transport_event_id = :thread_id "
                "OR m.thread_root_event_id = :thread_id)"
            )
        else:
            thread_sql = "m.thread_root_event_id IS NULL"

        # One LATERAL index scan per member using each member's own floor and
        # LIMIT 1 on (room_id, seq DESC), avoiding a shared min_floor scan/sort
        # when another member in the room is dormant.
        latest_rows = (
            await session.execute(
                text(
                    "SELECT v.sender_id, m.seq, m.content "
                    "FROM unnest(CAST(:senders AS text[]), CAST(:floors AS bigint[])) "
                    "  AS v(sender_id, floor) "
                    "JOIN LATERAL ("
                    "  SELECT seq, content FROM messages m "
                    "  WHERE m.tenant_id = :tenant_id "
                    "    AND m.room_id = :room_id "
                    "    AND m.sender_id = v.sender_id "
                    "    AND m.event_type = 'm.room.message' "
                    "    AND m.seq > v.floor "
                    "    AND NOT (m.content ? :auto_flag) "
                    "    AND NOT (m.content ? :said_flag) "
                    f"   AND {thread_sql} "
                    "  ORDER BY m.seq DESC "
                    "  LIMIT 1"
                    ") m ON TRUE"
                ),
                {
                    "senders": sender_ids,
                    "floors": sender_floors,
                    "tenant_id": self.tenant_id,
                    "room_id": self.room_id,
                    "auto_flag": AUTO_REPLY_FLAG,
                    "said_flag": SAID_FOR_AGENT_FLAG,
                    "thread_id": thread_id,
                },
            )
        ).all()

        notices: dict[str, str] = {}
        for sender_id, seq, content in latest_rows:
            member = member_by_sender.get(sender_id)
            if member is None:
                continue
            aid = member.agent.id
            if seq <= floors[aid]:
                continue
            if not isinstance(content, dict) or CROSS_ROOM_POST_KEY not in content:
                continue
            marker = content[CROSS_ROOM_POST_KEY]
            from_room_id = (
                marker.get("from_room_id") if isinstance(marker, dict) else None
            )
            verified_id: str | None = None
            if isinstance(from_room_id, str) and from_room_id:
                found = await self._services.room_store.get_with_membership(
                    session, from_room_id, aid
                )
                if found is not None and found[1]:
                    verified_id = found[0].id
            if thread_id is not None:
                if verified_id is not None:
                    notices[aid] = (
                        "This replies to a post of yours made from outside this room "
                        f"(room {verified_id}) — call read_context if you need what you wrote."
                    )
                else:
                    notices[aid] = (
                        "This replies to a post of yours made from outside this room "
                        "— call read_context if you need what you wrote."
                    )
            else:
                if verified_id is not None:
                    notices[aid] = (
                        "Your last post in this room was made from outside it "
                        f"(room {verified_id}) — call read_context if you need what you wrote."
                    )
                else:
                    notices[aid] = (
                        "Your last post in this room was made from outside it "
                        "— call read_context if you need what you wrote."
                    )
        return notices

    async def get_by_transport_user_id(
        self, session: AsyncSession, transport_user_id: str
    ) -> Client | None:
        """Who posts as `transport_user_id`, for naming an arrival."""
        if transport_user_id not in self._clients:
            self._clients[
                transport_user_id
            ] = await self._client_store.get_by_transport_user_id(
                session, transport_user_id
            )
        return self._clients[transport_user_id]


class _RoomAddressing(AddressingResolver):
    """The addressing rules, answered from one row's `RoomReads`."""

    def __init__(
        self,
        reads: RoomReads,
        *,
        services: RecipientServices,
        client_store: ClientStore,
    ) -> None:
        super().__init__(
            room_store=services.room_store,
            room_role_store=services.room_role_store,
            client_store=client_store,
            agent_store=services.agent_store,
            external_user_store=services.external_user_store,
            live_connection_ids=services.connections.live_connection_ids,
        )
        self._reads = reads

    async def alias_of(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> str | None:
        if room_id != self._reads.room_id:
            return await super().alias_of(session, room_id, agent_id)
        return self._reads.alias_of(agent_id)

    async def role_of(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> str | None:
        if room_id != self._reads.room_id:
            return await super().role_of(session, room_id, agent_id)
        return (await self._reads.role_names(session)).get(agent_id)

    async def auto_addressed_room(
        self, session: AsyncSession, *, room_id: str, channel_type: str | None
    ) -> bool:
        count = self._reads.meta.agent_count
        if room_id != self._reads.room_id or count is None:
            return await super().auto_addressed_room(
                session, room_id=room_id, channel_type=channel_type
            )
        return channel_type == "direct" and count == 1

    async def group_of(self, session: AsyncSession, room_id: str) -> str | None:
        if room_id != self._reads.room_id:
            return await super().group_of(session, room_id)
        return self._reads.group_id

    async def claimed_accounts(self, session: AsyncSession, user_id: str) -> list[str]:
        read = super().claimed_accounts
        return await self._reads.claimed_accounts(
            user_id, lambda: read(session, user_id)
        )

    async def resolve_sender(
        self,
        session: AsyncSession,
        transport_user_id: str,
        content: Mapping[str, object] | None = None,
    ) -> SenderPrincipal | None:
        resolve = super().resolve_sender
        return await self._reads.sender(
            transport_user_id,
            content,
            lambda: resolve(session, transport_user_id, content),
        )


class _RoomBudgets:
    """A tenant's budgets read once for one row, and narrowed to the ones
    covering each agent the way `BudgetStore.standings` narrows them: the
    agent's own and the tenant-wide ones, in the same order."""

    def __init__(self, reads: RoomReads) -> None:
        self._reads = reads

    async def standings(
        self, session: AsyncSession, *, tenant_id: str, agent_id: str | None
    ) -> list[BudgetStanding]:
        every = await self._reads.standings(session)
        return [
            standing
            for standing in every
            if agent_id is None
            or standing.agent_id is None
            or standing.agent_id == agent_id
        ]


@dataclass
class _GroupStep:
    """What writing one file does to its post's pending row."""

    group_id: str
    total: int
    # The file the pending post's files are counted from, when the post was
    # pending as this file was decided; None when this file starts it.
    pending_from: int | None
    complete: bool


@dataclass(frozen=True)
class _Arrival:
    """The agent whose arrival a row is, and how a message that tags nobody
    reaches it in the room as it arrives, which its greeting says."""

    recipient: AgentRecipient
    reach: UntaggedReach


@dataclass
class _Plan:
    """What was decided for one row, before it is written."""

    deliveries: list[tuple[AgentRecipient, Delivery]] = field(default_factory=list)
    # The agent whose arrival this row is, when it is one.
    arrival: _Arrival | None = None
    group: _GroupStep | None = None
    # A message no rule delivered, which the decision service is asked about
    # once it has committed (`delivery/decision.py`): recorded in
    # `pending_decisions` with the message.
    undecided: bool = False
    # What the room is told once the row has committed, when it is told
    # anything: that agents have reached `FanOutLimits.agent_turns`.
    notice: str | None = None
    # The post, when what is undecided is a post of files.
    post: _UndecidedPost | None = None


@dataclass(frozen=True)
class _UndecidedPost:
    """A post of files marked undecided, as its pending row records it: the
    key its own events go under (its group's id, or its one file's id), and
    for a post of several files its group and the room row its files are
    counted from (None: the file being written now)."""

    message_key: str
    group_id: str | None
    from_seq: int | None


@dataclass(frozen=True)
class _ClaimedPost:
    """A post of files being decided after it committed: its files in the
    order they were written, the file that completed it, and whether every
    file arrived."""

    files: list[InboundMedia]
    lead: InboundMedia
    complete: bool


class Routed:
    """A row decided and written in its writer's transaction, and what is
    left to do once that transaction commits.

    The writer calls `committed()` after its commit and never before: a row
    rolled back must not wake an agent, greet anybody or post a reply.
    """

    def __init__(
        self,
        router: MessageRouter,
        reads: RoomReads | None,
        plan: _Plan,
        row: InboundEvent,
        *,
        seq: int,
        stored: list[tuple[str, int]],
        deadline_in: float | None,
        sent_by: RoomMember | None,
        announcement: str | None = None,
    ) -> None:
        self._router = router
        self._reads = reads
        self._plan = plan
        self._row = row
        # The row's place in its room.
        self.seq = seq
        self._stored = stored
        self._deadline_in = deadline_in
        # The agent that posted the row, when it is a message an agent posted.
        self._sent_by = sent_by
        # What the trigger would have announced for the row, when the writer
        # announces it and its own events itself once it has committed.
        self._announcement = announcement

    def committed(self) -> None:
        """Wake the agents the row is for, and leave the replies it owes to
        run in the background, in the order the room's rows were written.

        Never raises. The row is committed by now, and a writer told its send
        failed would send it again: a failure here is logged and counted, and
        costs only what it was about to do.
        """
        try:
            self._committed()
        except Exception:
            metrics().increment(ROUTING_FAILURES, {"stage": "after_commit"})
            logger.error(
                "Could not finish routing row %s after its commit; it is written "
                "and its own events are stored",
                self._row.event_id,
                exc_info=True,
            )

    def _committed(self) -> None:
        router = self._router
        announcer = router.services.announcer
        if self._announcement is not None and announcer is not None:
            announcer.announce(MESSAGE_CHANNEL, self._announcement)
            for agent_id, seq in self._stored:
                announcer.announce(
                    AGENT_EVENT_CHANNEL, agent_event_announcement(agent_id, seq)
                )
        for agent_id, seq in self._stored:
            router.services.event_buffer.ring(agent_id, seq)
        reads = self._reads
        if reads is None:
            return
        if self._sent_by is not None:
            log_security_event(
                SecuritySignal.AGENT_MESSAGE_SENT,
                tenant_id=reads.tenant_id,
                actor_user_id=None,
                target_type="room",
                target_id=reads.room_id,
                agent_id=self._sent_by.agent.id,
                room_id=reads.room_id,
                details={
                    "message_id": self._row.event_id,
                    "kind": "file" if isinstance(self._row, InboundMedia) else "text",
                },
            )
        plan = self._plan
        if plan.arrival is not None:
            router.services.connections.controllers.room_joined(
                plan.arrival.recipient.agent.id, reads.room_id
            )
        if self._deadline_in is not None:
            router.flush_groups_after(reads.tenant_id, self._deadline_in)
        work: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        row = self._row
        for recipient, delivery in plan.deliveries:
            if delivery.after is not None:
                work.append(
                    (
                        _owed_by(recipient),
                        _bind(
                            recipient,
                            delivery.after,
                            row,
                            checks_membership=delivery.checks_membership,
                        ),
                    )
                )
        if plan.arrival is not None:
            arrival = plan.arrival.recipient
            reach = plan.arrival.reach
            work.append(
                (
                    _owed_by(arrival),
                    _bind(arrival, lambda _row: arrival.greet(reach), row),
                )
            )
        warning = router.mention_warning(reads, row)
        if warning is not None:
            work.append(("A mention heads-up from Switch", warning))
        if plan.notice is not None:
            notice = plan.notice
            work.append(
                (
                    "The notice that agents have named one another long enough",
                    lambda: router.tell_room(reads, notice),
                )
            )
        if plan.undecided:
            router.wake_decisions(reads.tenant_id)
        if work:
            router.after_commit(reads.tenant_id, reads.room_id, work)


def _owed_by(recipient: AgentRecipient) -> str:
    return f"A reply owed by agent {recipient.agent.name}"


def _bind(
    recipient: AgentRecipient,
    after: Callable[[InboundEvent], Awaitable[None]],
    row: InboundEvent,
    *,
    checks_membership: bool = False,
) -> Callable[[], Awaitable[None]]:
    """The work `row` left the agent, run as the agent once the row has
    committed, and only while the agent is still a member of the room
    (`AgentRecipient.still_member`), which work that `checks_membership`
    asks itself before it says anything."""

    async def run() -> None:
        if not checks_membership and not await recipient.still_member():
            logger.info(
                "Agent %s was taken out of room %s after row %s was decided; "
                "what the row left it to say is not said",
                recipient.agent.name,
                row.room_id,
                row.event_id,
            )
            return
        try:
            await recipient.actor.connect()
            await after(row)
        except IntegrityError:
            # Taken out of the room, or deleted, after the check above and
            # before its own write: the agent's rows are gone.
            if await recipient.still_member():
                raise
            logger.info(
                "Agent %s was taken out of room %s, or deleted, while saying "
                "what row %s left it to say; it is not said",
                recipient.agent.name,
                row.room_id,
                row.event_id,
            )

    return run


class Removed:
    """An agent taken out of a room, and what is let go of once the removal
    has committed."""

    def __init__(
        self,
        router: MessageRouter,
        *,
        tenant_id: str,
        agent_id: str | None,
        room_id: str,
    ) -> None:
        self._router = router
        self._tenant_id = tenant_id
        self._agent_id = agent_id
        self._room_id = room_id

    async def committed(self) -> None:
        """Take the room off the agent's connections, whichever process holds
        them, and off a controller streaming the agent from here
        (`MessageRouter.release_room`).

        Never raises. The removal is committed by now, and a caller told it
        failed would remove the agent again: a failure here is logged and
        counted, and the process holding a connection that still claims the
        room lets it go when the membership signal reaches it.
        """
        if self._agent_id is None:
            return
        try:
            await self._router.release_room(
                self._tenant_id, self._agent_id, self._room_id
            )
        except Exception:
            metrics().increment(ROUTING_FAILURES, {"stage": "after_commit"})
            logger.error(
                "Could not release room %s from agent %s's connections after "
                "the agent was removed from it",
                self._room_id,
                self._agent_id,
                exc_info=True,
            )


@dataclass(frozen=True)
class _Unwritten:
    """A row about to be written, as `to_inbound` reads one.

    Everything but its place in the room and the time the database will
    stamp on it, which nothing that decides a row reads: an own event is
    built from the row once it is written (`Delivery.own_event`).
    """

    content: dict[str, Any]
    transport_event_id: str
    sender_id: str
    sent_at: Any
    event_type: str
    seq: int
    body: str | None
    sender_name: str | None
    formatted_body: str | None
    msgtype: str | None
    thread_root_event_id: str | None


# How many pieces of after-commit work (`_AfterCommit`) run at once, across
# every room of this process.
AFTER_COMMIT_AT_ONCE = 8


class _AfterCommit:
    """The replies and reports routed rows owe, run once each row's
    transaction has committed.

    Off the writer's path, as the consumers it replaced ran them: whoever
    wrote a message does not wait for an offline notice to be composed and
    posted. One task per room at a time, taking that room's work in the order
    its rows were written, so a room's notices and command answers come out
    in the order of the rows that caused them.

    Each piece of work runs in a context of its own, bound to its room's
    tenant: a writer's request context (its log fields, anything it bound)
    is not the context of the replies its message causes.
    """

    def __init__(self) -> None:
        self._queues: dict[str, deque[tuple[str, Callable[[], Awaitable[None]]]]] = {}
        self._runners: dict[str, asyncio.Task[None]] = {}
        # Rooms' work runs side by side, but only this many pieces at once:
        # rows written in many rooms together (a platform sending a burst)
        # would otherwise ask the pool for a session per room at once.
        self._slots = asyncio.Semaphore(AFTER_COMMIT_AT_ONCE)

    def add(
        self,
        tenant_id: str,
        room_id: str,
        work: list[tuple[str, Callable[[], Awaitable[None]]]],
    ) -> None:
        """Queue `work` for the room: what each piece is, for the log should
        it fail, and the piece itself."""
        queue = self._queues.setdefault(room_id, deque())
        queue.extend(work)
        if room_id not in self._runners:
            self._runners[room_id] = asyncio.get_running_loop().create_task(
                self._drain(tenant_id, room_id), context=contextvars.Context()
            )

    async def _drain(self, tenant_id: str, room_id: str) -> None:
        queue = self._queues[room_id]
        try:
            with tenant_scope(tenant_id), log_context(room_id=room_id):
                while queue:
                    what, run = queue.popleft()
                    try:
                        async with self._slots:
                            await run()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        metrics().increment(ROUTING_FAILURES, {"stage": "after_commit"})
                        logger.error(
                            "%s in room %s failed; the row it follows is written "
                            "and its own events are stored",
                            what,
                            room_id,
                            exc_info=True,
                        )
        finally:
            del self._queues[room_id]
            del self._runners[room_id]

    async def idle(self) -> None:
        """Wait until every room's work, including work added meanwhile, is
        done."""
        while self._runners:
            await asyncio.gather(*self._runners.values(), return_exceptions=True)


class MessageRouter:
    """Decides every room row as it is written. One per process."""

    # The room and workspace ceilings this process holds its share of
    # (`use_ceilings`); None where nothing set them, which holds none.
    send_ceilings: SendCeilings | None = None

    def __init__(
        self,
        *,
        services: RecipientServices,
        message_store: MessageStore,
        client_store: ClientStore,
        budget_store: BudgetStore,
        conversation: ConversationRules,
        decisions: DynamicDecisionClient | None,
        decision_gate: DecisionGate,
        decision_max_age_seconds: float,
        send_limits: SendLimits,
        media_limits: MediaLimits,
        fan_out: FanOutLimits,
    ) -> None:
        """`decisions` is the decision client, None for a router that never
        routes by decision (an admin tool's), and
        `decision_gate` the operator's kill switch and this process's breaker
        in front of it (`decision/gate.py`). A message still waiting for a
        decision after `decision_max_age_seconds` is dropped. `send_limits` are
        what every sender is held to: each row
        stored is held to its length here, and the paths a person or an agent
        sends by admit their messages through it first. `media_limits` are
        what each post's files are held to before they are stored."""
        self.services = services
        self.send_limits = send_limits
        self.media_limits = media_limits
        self._fan_out = fan_out
        self._messages = message_store
        self._conversation = conversation
        self._decisions = decisions
        self._decision_gate = decision_gate
        self._decision_max_age_seconds = decision_max_age_seconds
        self._pending = PendingDecisionStore()
        # How the room is told auto-route is unavailable: as Switch's admin
        # client, which the client factory builds after this router.
        self._notices: Callable[[str, str, str], Awaitable[None]] | None = None
        # The pass deciding each tenant's waiting messages in this process,
        # and the tenants woken again while theirs ran.
        self._decision_runs: dict[str, asyncio.Task[None]] = {}
        self._decision_again: set[str] = set()
        self._decision_slots = asyncio.Semaphore(DECISIONS_AT_ONCE)
        self._client_store = client_store
        self._budget_store = budget_store
        self._transports: Callable[[Actor[ClientConfig]], MessageTransport] | None = (
            None
        )
        # The identity each agent posts its replies under, one per agent,
        # kept so its transport's room lookups are made once.
        self._posters: dict[str, AgentActor] = {}
        # The "machine is waking" notices posted for each agent's rooms.
        self._cloud_waking: dict[str, set[tuple[str, int]]] = {}
        self._after = _AfterCommit()
        self._admin_for: Callable[[str], SystemActor | None] | None = None
        self._timers: set[asyncio.TimerHandle] = set()
        self._flushes: set[asyncio.Task[None]] = set()
        # The pass deciding each tenant's due posts, and the tenants whose
        # deadlines came while theirs ran (`flush_groups_after`).
        self._flush_runs: dict[str, asyncio.Task[None]] = {}
        self._flush_again: set[str] = set()

    def use_ceilings(self, ceilings: SendCeilings) -> None:
        """The room and workspace ceilings every person's and agent's message
        and room command is held to, as it is sent (`send_ceilings.py`)."""
        self.send_ceilings = ceilings

    def use_notices(self, post: Callable[[str, str, str], Awaitable[None]]) -> None:
        """How a room is told auto-route is unavailable: `post(tenant_id,
        transport_room_id, body)` posts an admin notice there."""
        self._notices = post

    def use_transports(
        self, transport_for: Callable[[Actor[ClientConfig]], MessageTransport]
    ) -> None:
        """How an agent's replies are posted: through a transport like every
        other client's (`ClientFactory.transport_for`), so they are routed in
        turn. Given by the client factory, which is built with this router."""
        self._transports = transport_for

    # ── Writing a row ─────────────────────────────────────────────────────────

    @overload
    async def store(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        room_id: str,
        transport_room_id: str,
        message: Message,
        attachments: list[MessageAttachment],
        unless_stored: Literal[False] = False,
    ) -> Routed: ...

    @overload
    async def store(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        room_id: str,
        transport_room_id: str,
        message: Message,
        attachments: list[MessageAttachment],
        unless_stored: bool,
    ) -> Routed | None: ...

    async def store(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        room_id: str,
        transport_room_id: str,
        message: Message,
        attachments: list[MessageAttachment],
        unless_stored: bool = False,
    ) -> Routed | None:
        """Decide `message` for every agent in its room, write it, and store
        the own events decided for it, all in the caller's transaction.

        The caller commits, then calls `Routed.committed()`.

        With `unless_stored`, a message whose `transport_event_id` is already
        stored is neither written nor routed again, and None comes back: the
        id was derived from what caused the write (`transport/derived_ids.py`),
        and an earlier run of the same cause wrote it and owed what it owed.

        Raises `MessageTooLong`, before anything is read or written, for a
        body longer than any row may be (`SendLimits.require_row_length`).
        """
        self.send_limits.require_row_length(message.body)
        reads = await RoomReads.load(
            session,
            services=self.services,
            client_store=self._client_store,
            budget_store=self._budget_store,
            tenant_id=tenant_id,
            room_id=room_id,
        )
        if reads is not None and reads.read_only is not None:
            await self._require_writable(session, reads, message)
        plan = _Plan()
        if reads is not None:
            unwritten = to_inbound(
                # A row is decided before it is written; see `_Unwritten`.
                cast("Message", _unwritten(message)),
                attachments,
                transport_room_id=transport_room_id,
            )
            plan = await self._decide(
                session, reads, unwritten, sender_client_id=message.sender_client_id
            )
            self._admit_reach(reads, message, plan)
        # With an announcer, the row and its own events are announced once the
        # caller has committed (`Routed.committed`), in a batch, rather than by
        # the triggers from inside this transaction (`announcer.py`).
        announced_by_writer = self.services.announcer is not None
        if not unless_stored:
            await self._messages.create(
                session,
                message,
                attachments,
                announced_by_writer=announced_by_writer,
            )
        elif not await self._messages.create_unless_stored(
            session,
            message,
            attachments,
            announced_by_writer=announced_by_writer,
        ):
            return None
        if reads is not None and await self._joined_since(session, reads):
            # An agent's arrival committed between the reads and the room's
            # lock, so it comes before this row in the room and the row is
            # for it as much as for the members read. Rare enough to decide
            # the row again, inside the lock, from the members as they are.
            reads = await RoomReads.load(
                session,
                services=self.services,
                client_store=self._client_store,
                budget_store=self._budget_store,
                tenant_id=tenant_id,
                room_id=room_id,
            )
            plan = _Plan()
            if reads is not None:
                plan = await self._decide(
                    session,
                    reads,
                    unwritten,
                    sender_client_id=message.sender_client_id,
                )
                self._admit_reach(reads, message, plan)
        row = to_inbound(message, attachments, transport_room_id=transport_room_id)
        deadline_in: float | None = None
        stored: list[tuple[str, int]] = []
        if reads is not None:
            if plan.group is not None:
                deadline_in = await self._step_group(session, reads, plan, row)
            if plan.undecided:
                post = plan.post
                await self._pending.add(
                    session,
                    tenant_id=tenant_id,
                    room_id=room_id,
                    room_seq=message.seq,
                    message_key=(
                        message.transport_event_id if post is None else post.message_key
                    ),
                    group_id=None if post is None else post.group_id,
                    from_seq=(
                        None
                        if post is None or post.group_id is None
                        else (
                            post.from_seq if post.from_seq is not None else message.seq
                        )
                    ),
                )
            await self._count_agent_turns(session, reads, message, plan)
            stored = await self._store_own_events(
                session,
                reads,
                [
                    *plan.deliveries,
                    *await self._context_deliveries(
                        session,
                        reads,
                        plan,
                        row,
                        sender_client_id=message.sender_client_id,
                    ),
                ],
                row,
            )
        return Routed(
            self,
            reads,
            plan,
            row,
            seq=message.seq,
            stored=stored,
            deadline_in=deadline_in,
            sent_by=(
                reads.member(message.sender_client_id)
                if reads is not None and isinstance(row, InboundMessage)
                else None
            ),
            announcement=(
                message_announcement(
                    room_id, message.seq, message.id, message.event_type
                )
                if announced_by_writer
                else None
            ),
        )

    def _admit_reach(self, reads: RoomReads, message: Message, plan: _Plan) -> None:
        """Raise `TooManyAddressed` for a message naming more agents than one
        may, and `AgentTurnsHeld` for an agent's message naming an agent once
        agents have named one another as long as they may with no person
        writing. Before the row is written, so a refused one writes nothing."""
        named = sum(1 for _, delivery in plan.deliveries if delivery.named)
        if named > self._fan_out.max_addressed:
            logger.warning(
                "Refused a message naming %d agents in room %s (at most %d)",
                named,
                reads.room_id,
                self._fan_out.max_addressed,
            )
            raise TooManyAddressed(named, self._fan_out.max_addressed)
        most = self._fan_out.agent_turns
        if (
            most
            and named
            and reads.agent_turns >= most
            and reads.member(message.sender_client_id) is not None
        ):
            logger.warning(
                "Refused an agent's message naming an agent in room %s: agents "
                "have named one another in %d messages in a row with no person",
                reads.room_id,
                reads.agent_turns,
            )
            raise AgentTurnsHeld(most)

    async def _count_agent_turns(
        self, session: AsyncSession, reads: RoomReads, message: Message, plan: _Plan
    ) -> None:
        """Count an agent's message that names an agent towards
        `FanOutLimits.agent_turns`, telling the room once the count reaches
        it, and start the count again when a person writes."""
        most = self._fan_out.agent_turns
        if not most or message.sender_client_id is None:
            return
        if reads.member(message.sender_client_id) is not None:
            if any(delivery.named for _, delivery in plan.deliveries):
                turns = await self.services.room_store.count_agent_turn(
                    session, reads.room_id
                )
                if turns == most:
                    plan.notice = agent_turns_reached(most)
        elif reads.agent_turns:
            await self.services.room_store.reset_agent_turns(
                session, reads.room_id, message.sender_client_id
            )

    async def tell_room(self, reads: RoomReads, body: str) -> None:
        """Post `body` in the room as Switch's notice."""
        if self._notices is None:
            logger.warning(
                "Room %s could not be told %r: no admin client posts notices in "
                "this process",
                reads.room_id,
                body,
            )
            return
        await self._notices(reads.tenant_id, reads.transport_room_id, body)

    @staticmethod
    async def _require_writable(
        session: AsyncSession, reads: RoomReads, message: Message
    ) -> None:
        """Refuse `message` in a frozen or archived room unless it is one of
        the rows such a room still takes (`room_read_only.py`)."""
        assert reads.read_only is not None
        if written_regardless(message.event_type):
            return
        if (
            needs_sender_check(message.event_type, message.content or {})
            and message.sender_client_id is not None
            and await session.scalar(
                select(Client.type).where(Client.id == message.sender_client_id)
            )
            == SYSTEM_CLIENT_TYPE
        ):
            return
        logger.warning(
            "Refused a %s from %s in room %s: the room is %s",
            message.event_type,
            message.sender_id,
            reads.room_id,
            reads.read_only,
        )
        raise RoomReadOnly(reads.meta.name, reads.read_only)

    @staticmethod
    async def _joined_since(session: AsyncSession, reads: RoomReads) -> bool:
        """Whether an agent became a member of the room after `reads` read
        its members. Read with the room's lock held, when every arrival
        numbered before the row being written has committed."""
        known = {member.client_id for member in reads.members}
        now = {
            row.client_id
            for row in await _AGENT_MEMBERS.all(session, {"room_id": reads.room_id})
        }
        return bool(now - known)

    async def membership_changed(self, change: tuple[str, str, str]) -> None:
        """Bring what this process holds in memory for an agent up to date
        with a membership written by any process: `change` is the tenant, the
        client and the room of a `membership.changed` signal.

        The membership's own consequences (the greeting, the arrival handed
        to the agents listening for joins, the agent's events in a room it
        left, the room taken off the agent's connections wherever they are)
        were taken care of once, by the process that wrote it. What is left
        is per process: the rooms this process keeps for an agent run by a
        controller, which say where the agent is present; and, should the
        writer have failed to release them, the claims of the connections
        this process holds. The writer did all of it as it wrote, so for it
        this finds nothing to do.
        """
        tenant_id, client_id, room_id = change
        controllers = self.services.connections.controllers
        mark = controllers.room_mark()
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            found = (
                await session.execute(
                    select(
                        Agent.id,
                        select(ClientRoom.room_id)
                        .where(
                            ClientRoom.client_id == client_id,
                            ClientRoom.room_id == room_id,
                        )
                        .exists(),
                    ).where(Agent.client_id == client_id)
                )
            ).first()
        if found is None:
            return
        agent_id, member = found
        connections = self.services.connections
        controllers.room_read(agent_id, room_id, member=member, mark=mark)
        if member:
            return
        if any(room_id in conn.rooms for conn in connections.held_here(agent_id)):
            await self._release_claims(tenant_id, agent_id, room_id)

    async def recheck_agent_rooms(self, tenant_id: str) -> None:
        """Compare what this process holds in memory for the tenant's agents
        with their memberships, and repair any difference: the periodic
        re-check behind `membership_changed`, for a signal that never came.

        A read and nothing more when nothing changed, and nothing at all when
        this process holds no claim and keeps no rooms for a managed agent.
        """
        connections = self.services.connections
        controllers = connections.controllers
        mark = controllers.room_mark()
        claimed = connections.claims_held_here()
        kept = controllers.rooms_kept()
        agents = {
            agent_id
            for agent_id in set(claimed) | set(kept)
            if self._held_tenant(agent_id) in (tenant_id, None)
        }
        if not agents:
            return
        rows: list[Row[tuple[str, str]]] = []
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            for batch in batched(sorted(agents), RECHECK_AGENTS_PER_QUERY):
                rows.extend(
                    (
                        await session.execute(
                            select(Agent.id, ClientRoom.room_id)
                            .outerjoin(
                                ClientRoom, ClientRoom.client_id == Agent.client_id
                            )
                            .where(Agent.id.in_(batch))
                        )
                    ).all()
                )
        memberships: dict[str, set[str]] = {}
        for agent_id, room_id in rows:
            rooms = memberships.setdefault(agent_id, set())
            if room_id is not None:
                rooms.add(room_id)
        # Only the agents of this tenant come back; the rest are another
        # tenant's to check.
        for agent_id, rooms in memberships.items():
            for room_id in sorted(claimed.get(agent_id, set()) - rooms):
                await self._release_claims(tenant_id, agent_id, room_id)
            if agent_id in kept:
                for room_id in kept[agent_id] | rooms:
                    controllers.room_read(
                        agent_id, room_id, member=room_id in rooms, mark=mark
                    )

    def _held_tenant(self, agent_id: str) -> str | None:
        """The tenant of an agent this process holds a connection or a
        controller's rooms for, or None when it does not know: such an agent
        is checked in every tenant."""
        connections = self.services.connections
        binding = connections.controllers.binding(agent_id)
        if binding is not None:
            return binding.tenant_id
        return connections.tenant_of_agent(agent_id)

    async def release_room(self, tenant_id: str, agent_id: str, room_id: str) -> None:
        """Take a room the agent is no longer in off a controller streaming
        the agent from here, and off its connections, whichever process holds
        them. The controller first: it is this process's memory and cannot
        fail, and the claims are a write that can."""
        self.services.connections.controllers.room_left(agent_id, room_id)
        await self._release_claims(tenant_id, agent_id, room_id)

    async def _release_claims(
        self, tenant_id: str, agent_id: str, room_id: str
    ) -> None:
        """Take the room off every connection of the agent's that claims it.

        A claim outlives the membership it was checked against
        (`require_room_member` runs when the room is claimed and never again).
        Claims are recorded for every process, so this is a recorded move
        (`AgentConnectionRegistry.recorded`): the agent's claims are read
        again from the rows, the room is taken off whichever connection holds
        it, here or in another process, and the change is written and
        signalled to the process holding that connection.
        """
        connections = self.services.connections
        with tenant_scope(tenant_id):
            async with (
                connections.slots(agent_id),
                connections.recorded(agent_id),
            ):
                connections.release_room_everywhere(agent_id, room_id)

    async def remove(
        self, session: AsyncSession, *, tenant_id: str, client_id: str, room_id: str
    ) -> Removed:
        """Forget an agent's own events in a room it is being taken out of,
        in the caller's transaction, the one that removes the membership.
        Nothing to do for a client that is not an agent.

        The caller commits, then calls `Removed.committed()`.
        """
        agent_id = await session.scalar(
            select(Agent.id).where(Agent.client_id == client_id)
        )
        if agent_id is not None:
            await self.services.event_buffer.forget_room(
                session, agent_id=agent_id, room_id=room_id
            )
        return Removed(self, tenant_id=tenant_id, agent_id=agent_id, room_id=room_id)

    # ── Deciding ──────────────────────────────────────────────────────────────

    async def _decide(
        self,
        session: AsyncSession,
        reads: RoomReads,
        event: InboundEvent,
        *,
        sender_client_id: str | None,
    ) -> _Plan:
        # Nobody's own event is the row they wrote themselves.
        recipients = [
            self._recipient(reads, member)
            for member in reads.members
            if member.client_id != sender_client_id
        ]
        if isinstance(event, InboundMembership):
            return await self._decide_arrival(
                session, reads, recipients, event, sender_client_id
            )
        if isinstance(event, InboundMedia):
            return await self._decide_file(session, reads, recipients, event)
        if isinstance(event, InboundCustomEvent):
            return await self._decide_custom(recipients, event)
        assert isinstance(event, InboundMessage)
        return await self._decide_message(session, reads, recipients, event)

    async def _decide_message(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        event: InboundMessage,
    ) -> _Plan:
        deliveries = [
            (
                recipient,
                await _decided(
                    recipient, event, lambda: recipient.decide_message(session, event)
                ),
            )
            for recipient in recipients
        ]
        if not any(delivery.named for _, delivery in deliveries):
            # No rule named any agent in the room (no name, alias, held role
            # or direct room), so the message is the room's conversation:
            # every agent that reads the room reads it from `messages`. This
            # is the one place a message is found to address no agent by any
            # explicit rule, and so where following the conversation may
            # still hand it to one.
            return await self._follow_the_conversation(
                session, reads, recipients, event
            )
        return _Plan(deliveries=deliveries)

    async def _follow_the_conversation(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        event: InboundMessage,
    ) -> _Plan:
        """The agents a message that names nobody reaches anyway, by the rules
        in `delivery/conversation.py`. Most chatter is settled by `may_follow`
        without a read; past it, what the rules read is read once for the
        room and shared by every agent's decision.

        A message they deliver to nobody is marked undecided, for the decision
        service to be asked about once it has committed, when the room has
        automatic routing on (`_asks_for_a_decision`)."""
        # Not stamped until written (`_Unwritten`); the database stamps it
        # with its own clock a moment from now.
        conversation = await self._conversation_of(
            session,
            reads,
            recipients,
            ConversationMessage(
                event_id=event.event_id,
                sender=event.sender,
                body=event.body or "",
                content=event.content,
                thread_root_id=event.thread_root_id,
                sent_at=datetime.now(UTC),
            ),
        )
        if conversation is None:
            return _Plan()
        deliveries: list[tuple[AgentRecipient, Delivery]] = []
        # The refusal the room's one agent posts for a sender it may not
        # answer (`AgentRecipient.decide_follow_up`): work left for after the
        # commit, not a delivery.
        refusals: list[tuple[AgentRecipient, Delivery]] = []
        routes: list[ConversationRoute] = []
        for recipient in recipients:
            decision = await conversation.decide(
                session,
                agent=recipient.agent,
                agent_user_id=recipient.transport_user_id,
            )
            delivery = await recipient.decide_follow_up(session, event, decision)
            if delivery.own_event is not None:
                deliveries.append((recipient, delivery))
                if decision.route is not None:
                    routes.append(decision.route)
            elif delivery.after is not None:
                refusals.append((recipient, delivery))
        if not deliveries and conversation.auto_route_on:
            if await self._asks_for_a_decision(session, conversation):
                count_untagged("decided")
                return _Plan(deliveries=refusals, undecided=True)
            if await conversation.from_a_person(session):
                count_untagged(
                    "skipped_empty"
                    if not conversation.message.body.strip()
                    else "skipped_small_talk"
                )
        elif deliveries and routes:
            count_untagged(_ROUTE_OUTCOMES[routes[0]])
        elif (
            not deliveries
            and conversation.mode is RoutingMode.MENTIONS_ONLY
            and await conversation.from_a_person(session)
        ):
            count_untagged("mentions_only")
        elif (
            not deliveries
            and await self._gate_held_back(session, reads)
            and await conversation.from_a_person(session)
        ):
            count_untagged("gate_closed")
        return _Plan(deliveries=deliveries + refusals)

    async def _conversation_of(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        message: ConversationMessage,
    ) -> RoomConversation | None:
        """`message`'s room as the follow-the-conversation rules read it, for
        a message or a post of files that names nobody; None when
        `may_follow` settles that no rule can apply, without a read."""
        rules = self._conversation
        meta = reads.meta
        if not recipients or not may_follow(
            rules.settings, channel_type=meta.channel_type, message=message
        ):
            return None
        routing = self.routing_of(meta)
        mode = routing.mode
        if mode is RoutingMode.AUTO_ROUTE and not await self._auto_routes(
            session, reads
        ):
            mode = RoutingMode.FOLLOW_UPS
        return rules.for_message(
            addressing=reads.addressing,
            room_id=reads.room_id,
            channel_type=meta.channel_type,
            mode=mode,
            agent_id=routing.agent_id,
            message=message,
        )

    def routing_of(self, meta: RoomMeta) -> ResolvedRouting:
        """The room's routing mode: its own choice, else its workspace's
        default, else the server's (`decision/routing.py`)."""
        return resolve_choice(
            meta.routing_choice,
            meta.workspace_default_routing,
            self._conversation.settings.default_routing,
        )

    async def _auto_routes(self, session: AsyncSession, reads: RoomReads) -> bool:
        """Whether auto-route can act in an Auto-route room: the server routes
        by decision, the room's workspace has a decision backend
        (`decision/settings.py`), and neither the operator's kill switch nor
        the breaker has paused decisions (`decision/gate.py`). Where it
        cannot, the room acts as Follow-ups, thread follow-ups included."""
        return (
            self._decisions is not None
            and await self._decisions.available(session, reads.tenant_id)
            and self._decision_gate.allows_decisions()
        )

    async def _gate_held_back(self, session: AsyncSession, reads: RoomReads) -> bool:
        """Whether an Auto-route room would route by decision but for the
        operator's kill switch or the breaker (`decision/gate.py`)."""
        return (
            self._decisions is not None
            and self.routing_of(reads.meta).mode is RoutingMode.AUTO_ROUTE
            and not self._decision_gate.allows_decisions()
            and await self._decisions.available(session, reads.tenant_id)
        )

    @staticmethod
    async def _asks_for_a_decision(
        session: AsyncSession, conversation: RoomConversation
    ) -> bool:
        """Whether a message that has passed `may_follow` and that no rule
        delivered, in a room routing by decision, is one to ask the decision
        service about: a person's message with text that is not small talk."""
        body = conversation.message.body
        return (
            bool(body.strip())
            and not is_small_talk(body)
            and await conversation.from_a_person(session)
        )

    # ── Deciding what no rule delivered (`delivery/decision.py`) ──────────────

    def wake_decisions(self, tenant_id: str) -> None:
        """Decide the tenant's waiting messages now, in the background: a
        message marked undecided has just committed. A pass already running
        for the tenant runs once more instead."""
        if self._decisions is None:
            return
        if tenant_id in self._decision_runs:
            self._decision_again.add(tenant_id)
            return
        self._decision_runs[tenant_id] = asyncio.get_running_loop().create_task(
            self._decide_pending_logged(tenant_id), context=contextvars.Context()
        )

    async def _decide_pending_logged(self, tenant_id: str) -> None:
        try:
            while True:
                self._decision_again.discard(tenant_id)
                try:
                    await self.decide_pending(tenant_id)
                except Exception:
                    metrics().increment(ROUTING_FAILURES, {"stage": "decision"})
                    logger.error(
                        "Could not decide the waiting messages of tenant %s; the "
                        "next sweep tries again",
                        tenant_id,
                        exc_info=True,
                    )
                if tenant_id not in self._decision_again:
                    return
        finally:
            self._decision_runs.pop(tenant_id, None)

    async def decide_pending(self, tenant_id: str) -> int:
        """Decide the tenant's messages waiting for the decision service, and
        return how many were settled.

        Every process runs this, woken when a message it wrote commits and on
        a sweep (`DECISION_SWEEP_SECONDS`), so a message whose process stopped
        is decided by another, or by the same after a restart. Rows older than
        `DECISION_PENDING_MAX_AGE_SECONDS` are dropped first. Each pass claims
        the oldest waiting message of up to `_DECISION_BATCH` rooms and decides
        them side by side, a room's messages in order. A message that fails
        to be decided for a reason other than the service keeps its claim
        until the lease lapses, so it does not hold up the rest.
        """
        decisions = self._decisions
        if decisions is None:
            return 0
        factory = self.services.session_factory
        async with tenant_session(factory, tenant_id) as session:
            expired = await self._pending.expire(
                session,
                tenant_id=tenant_id,
                max_age_seconds=self._decision_max_age_seconds,
            )
            await session.commit()
        for pending in expired:
            with tenant_scope(tenant_id), log_context(room_id=pending.room_id):
                self._record_settled(
                    pending,
                    outcome="expired",
                    reason=(
                        f"it waited more than {self._decision_max_age_seconds}s for "
                        "a decision (the server was down or busy), so no agent "
                        "receives it"
                    ),
                    decision_id=None,
                    asked=None,
                    agent=None,
                )
        settled = 0
        # Long enough to cover one decision call (they run side by side), and
        # no longer: after a crash, a claimed message waits out the lease
        # before another worker takes it, and DECISION_PENDING_MAX_AGE_SECONDS
        # counts from when it was posted.
        lease = decision_lease_seconds(decisions.timeout_seconds)
        while True:
            async with tenant_session(factory, tenant_id) as session:
                claimed = await self._pending.claim(
                    session,
                    tenant_id=tenant_id,
                    lease_seconds=lease,
                    limit=_DECISION_BATCH,
                )
                await session.commit()
            if not claimed:
                return settled
            outcomes = await asyncio.gather(
                *(self._decide_claimed(tenant_id, pending) for pending in claimed),
                return_exceptions=True,
            )
            for pending, outcome in zip(claimed, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    metrics().increment(ROUTING_FAILURES, {"stage": "decision"})
                    logger.error(
                        "Could not decide message %s in room %s; it is tried "
                        "again once its claim lapses, until it expires",
                        pending.message_key,
                        pending.room_id,
                        exc_info=outcome,
                    )
                else:
                    settled += 1

    async def _decide_claimed(self, tenant_id: str, pending: Pending) -> None:
        """Ask the decision service about one claimed message and settle it:
        deliver it to the agent the service names, to the room's triage agent
        when the service fails, or to nobody."""
        decisions = self._decisions
        assert decisions is not None
        room_id = pending.room_id
        decision_id = uuid.uuid4().hex
        with (
            tenant_scope(tenant_id),
            log_context(room_id=room_id, decision_id=decision_id),
        ):
            async with self._decision_slots:
                async with tenant_session(
                    self.services.session_factory, tenant_id
                ) as session:
                    reads = await self._reads_now(session, tenant_id, room_id)
                    message = await session.scalar(
                        select(Message).where(
                            Message.room_id == room_id, Message.seq == pending.room_seq
                        )
                    )
                    room = await session.get(Room, room_id)
                    row = (
                        to_inbound(
                            message,
                            (
                                await self._messages.attachments_for(
                                    session, [message.id]
                                )
                            ).get(message.id, []),
                            transport_room_id=reads.transport_room_id,
                        )
                        if reads is not None and message is not None
                        else None
                    )
                    post = (
                        await self._claimed_post(session, reads, pending, row)
                        if reads is not None and isinstance(row, InboundMedia)
                        else None
                    )
                    if (
                        reads is None
                        or room is None
                        or not isinstance(row, InboundMessage)
                    ):
                        await self._settle(
                            tenant_id,
                            pending,
                            "the room or message is gone",
                            decision_id,
                        )
                        return
                    if self.routing_of(reads.meta).mode is not RoutingMode.AUTO_ROUTE:
                        await self._settle(
                            tenant_id, pending, "auto-route was turned off", decision_id
                        )
                        return
                    asked_about = (
                        row if post is None else post_anchor(post.files, post.lead)
                    )
                    candidates = [
                        recipient
                        for recipient in self._others(reads, row)
                        if await recipient.admits(session, asked_about)
                    ]
                    if not candidates:
                        await self._settle(
                            tenant_id,
                            pending,
                            "no agent here may answer the sender, so the decision "
                            "service is not asked",
                            decision_id,
                        )
                        return
                    assert message is not None
                    conversation = self._conversation.for_message(
                        addressing=reads.addressing,
                        room_id=room_id,
                        channel_type=reads.meta.channel_type,
                        mode=RoutingMode.AUTO_ROUTE,
                        agent_id=None,
                        message=(
                            ConversationMessage(
                                event_id=row.event_id,
                                sender=row.sender,
                                body=row.body or "",
                                content=row.content,
                                thread_root_id=row.thread_root_id,
                                # A `DateTime` column, typed `str` on the model.
                                sent_at=cast("datetime", message.sent_at),
                            )
                            if post is None
                            else _post_as_message(post.files, lead=post.lead, live=None)
                        ),
                    )
                    request = await decision_request(
                        session,
                        room=room,
                        members=reads.members,
                        roles=await reads.role_names(session),
                        conversation=conversation,
                        message=(
                            row if post is None else post_anchor(post.files, post.lead)
                        ),
                        files=[] if post is None else post.files,
                        candidates=candidates,
                    )
                    fallback_id = reads.meta.auto_route_fallback_agent_id
                    transport_room_id = reads.transport_room_id
            gate = self._decision_gate
            if not gate.may_ask():
                async with self._decision_slots:
                    await self._settle(tenant_id, pending, gate.refusal(), decision_id)
                return
            outcome = await decisions.decide(
                request, tenant_id=tenant_id, room_id=room_id, decision_id=decision_id
            )
            # The breaker is about the server's decision service; a workspace's
            # own endpoint failing says nothing about it.
            counts_for_gate = (
                not isinstance(outcome, Unavailable) and outcome.backend != "endpoint"
            )
            if isinstance(outcome, Unavailable):
                async with self._decision_slots:
                    await self._settle(
                        tenant_id,
                        pending,
                        "the workspace has no decision service now, so it is not asked",
                        decision_id,
                    )
                return
            asked = AskedBackend(
                candidates=len(candidates),
                outcome=outcome,
                attachments=len(request.message.attachments),
                attachments_in_context=sum(
                    1
                    for earlier in (*request.thread, *request.recent)
                    if earlier.attachments
                ),
            )
            if isinstance(outcome, Decided):
                if counts_for_gate:
                    gate.record_success()
                chosen_name = outcome.answer.agent
                await self._deliver_decided(
                    tenant_id,
                    pending,
                    row,
                    pick=(
                        None
                        if chosen_name is None
                        else lambda recipient: recipient.agent.name == chosen_name
                    ),
                    reason="decided",
                    transport_room_id=transport_room_id,
                    notice=False,
                    decision_id=decision_id,
                    asked=asked,
                    post=post,
                )
                return
            if counts_for_gate:
                gate.record_failure(outcome.reason)
            await self._deliver_decided(
                tenant_id,
                pending,
                row,
                pick=(
                    None
                    if fallback_id is None
                    else lambda recipient: recipient.agent.id == fallback_id
                ),
                reason="fallback",
                transport_room_id=transport_room_id,
                # No notice once the breaker is open: rooms follow the
                # follow-up rules until it closes.
                notice=gate.state != "open",
                decision_id=decision_id,
                asked=asked,
                post=post,
            )

    async def _claimed_post(
        self,
        session: AsyncSession,
        reads: RoomReads,
        pending: Pending,
        row: InboundMedia,
    ) -> _ClaimedPost:
        """The post a claimed row is the last file of: the file alone, or
        its group's files counted from the row it was recorded with, up to
        this one."""
        if pending.group_id is None:
            return _ClaimedPost(files=[row], lead=row, complete=True)
        files, _ = await self._files_of(
            session,
            reads,
            pending.group_id,
            pending.from_seq if pending.from_seq is not None else row.seq,
        )
        files = [part for part in files if part.seq <= row.seq] or [row]
        group = parse_attachment_group(row.content)
        total = group[2] if group is not None else 1
        return _ClaimedPost(
            files=files,
            lead=row,
            complete=len({file_index(part) for part in files}) >= total,
        )

    async def _settle(
        self, tenant_id: str, pending: Pending, why: str, decision_id: str
    ) -> None:
        """Settle a waiting message nobody was asked about, saying why."""
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            finished = await self._pending.finish(
                session, tenant_id=tenant_id, pending=pending
            )
            await session.commit()
        self._record_settled(
            pending,
            outcome="unavailable" if finished else "settled_elsewhere",
            reason=why,
            decision_id=decision_id,
            asked=None,
            agent=None,
        )

    def _record_settled(
        self,
        pending: Pending,
        *,
        outcome: SettledOutcome,
        reason: str | None,
        decision_id: str | None,
        asked: AskedBackend | None,
        agent: str | None,
    ) -> None:
        """The one place an undecided message's end is recorded: its decision
        record, one log line with the fields as `decision.*`, and
        `switch.decision.settled` and `switch.decision.wait`. The room and
        tenant come from the log context the caller bound."""
        fields = decision_record_fields(
            pending,
            outcome=outcome,
            reason=reason,
            decision_id=decision_id,
            asked=asked,
            agent=agent,
        )
        wait_ms = fields["wait_ms"]
        assert isinstance(wait_ms, int)
        registry = metrics()
        registry.increment(DECISION_SETTLED, {"outcome": outcome})
        registry.observe(DECISION_WAIT, {"outcome": outcome}, wait_ms)
        text = " ".join(
            f"{name}={value}"
            for name, value in fields.items()
            if value is not None and name != "reason"
        )
        if reason is not None:
            text = f"{text} reason={reason}"
        logger.log(
            logging.WARNING if outcome == "expired" else logging.INFO,
            "Decision routing: %s",
            text,
            extra={STRUCTURED_FIELDS: {"decision": fields}},
        )

    async def _deliver_decided(
        self,
        tenant_id: str,
        pending: Pending,
        row: InboundMessage,
        *,
        pick: Callable[[AgentRecipient], bool] | None,
        reason: Literal["decided", "fallback"],
        transport_room_id: str,
        notice: bool,
        decision_id: str,
        asked: AskedBackend,
        post: _ClaimedPost | None,
    ) -> None:
        """Settle a decided message: in one transaction, delete its pending
        row and store the picked agent's own event, marked `routed_reason`,
        once the agent is checked again (still in the room, its policy and
        budget letting the sender through). A post of files (`post`) is
        delivered whole, as one message carrying every file. With `notice`,
        the backend failed, and the room is told at most once an hour
        (`DECISION_NOTICE_AT_KEY`). Either way the message's decision record
        is written.

        A row another process settled already, after this one's claim lapsed,
        is left alone: its delivery is that process's.
        """
        room_id = pending.room_id
        chosen: AgentRecipient | None = None
        delivery: Delivery | None = None
        stored = False
        tell_room = False
        async with self._decision_slots:
            async with tenant_session(
                self.services.session_factory, tenant_id
            ) as session:
                if not await self._pending.finish(
                    session, tenant_id=tenant_id, pending=pending
                ):
                    await session.rollback()
                    self._record_settled(
                        pending,
                        outcome="settled_elsewhere",
                        reason="another process settled it meanwhile; not delivered again",
                        decision_id=decision_id,
                        asked=asked,
                        agent=None,
                    )
                    return
                if pick is not None:
                    reads = await self._reads_now(session, tenant_id, room_id)
                    chosen = next(
                        (
                            recipient
                            for recipient in (self._others(reads, row) if reads else [])
                            if pick(recipient)
                        ),
                        None,
                    )
                    if chosen is not None:
                        delivery = (
                            await chosen.decide_routed(session, row, reason)
                            if post is None
                            else await chosen.decide_post(
                                session,
                                post.files,
                                named=False,
                                lead=post.lead,
                                complete=post.complete,
                                message_key=pending.message_key,
                                follow=None,
                                routed_reason=reason,
                            )
                        )
                        if delivery.own_event is not None:
                            own = delivery.own_event(row)
                            stored = (
                                await self.services.event_buffer.store(
                                    session,
                                    tenant_id=tenant_id,
                                    agent_id=chosen.agent.id,
                                    client_id=chosen.client_id,
                                    room_id=room_id,
                                    event=own.event,
                                    room_seq=own.room_seq,
                                    message_key=own.message_key,
                                )
                                is not None
                            )
                if notice:
                    tell_room = await self.services.room_store.claim_decision_notice(
                        session, room_id, every_seconds=DECISION_NOTICE_EVERY_SECONDS
                    )
                await session.commit()
        outcome, why = _settled_outcome(
            reason=reason,
            asked=asked,
            picked=pick is not None,
            chosen=chosen,
            delivery=delivery,
            stored=stored,
        )
        self._record_settled(
            pending,
            outcome=outcome,
            reason=why,
            decision_id=decision_id,
            asked=asked,
            agent=chosen.agent.name if chosen is not None else None,
        )
        if stored:
            assert chosen is not None and delivery is not None
            self.services.event_buffer.ring(chosen.agent.id)
            if delivery.after is not None:
                await chosen.actor.connect()
                await delivery.after(row)
        if tell_room:
            await self._tell_room(tenant_id, room_id, transport_room_id)

    async def hand_over(
        self, tenant_id: str, room_id: str, message_id: str, agent_id: str
    ) -> None:
        """Decide the room message `message_id` again for the agent
        `agent_id`, which has joined the room since the message was written,
        as it would have been decided had the agent been in the room then.

        This is how an agent invited from the notice saying it was not in the
        room picks up the message that tagged it (`invite_offers`). It gets
        what a mention gets: its own event when its addressing policy and
        budget let the sender through, a refusal posted when they do not, and
        a session started or an offline notice when it has none. A message
        that does not name the agent, or that it already has, is not handed
        over again, and owes nothing more.

        Nothing is handed over, and a warning says why, when the room or the
        message is gone, the agent is not a member, or the room takes no
        posts (frozen or archived), where no agent is woken.
        """
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            reads = await self._reads_now(session, tenant_id, room_id)
            message = await session.scalar(
                select(Message).where(
                    Message.room_id == room_id,
                    Message.transport_event_id == message_id,
                )
            )
            member = (
                next((m for m in reads.members if m.agent.id == agent_id), None)
                if reads is not None
                else None
            )
            row = (
                to_inbound(
                    message,
                    (await self._messages.attachments_for(session, [message.id])).get(
                        message.id, []
                    ),
                    transport_room_id=reads.transport_room_id,
                )
                if reads is not None and message is not None
                else None
            )
            gone: str | None = None
            if reads is None or message is None:
                gone = "the room or the message is gone"
            elif reads.read_only is not None:
                gone = f"the room is {reads.read_only}"
            elif member is None:
                gone = "the agent is not in the room"
            elif not isinstance(row, InboundMessage):
                gone = "it is not a message"
            if gone is not None:
                logger.warning(
                    "Hand-over: room=%s message=%s agent=%s not handed over: %s",
                    room_id,
                    message_id,
                    agent_id,
                    gone,
                )
                return
            assert reads is not None and member is not None
            assert isinstance(row, InboundMessage)
            recipient = self._recipient(reads, member)
            delivery = await recipient.decide_message(session, row)
            stored = False
            if delivery.own_event is not None:
                own = delivery.own_event(row)
                stored = (
                    await self.services.event_buffer.store(
                        session,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        client_id=recipient.client_id,
                        room_id=room_id,
                        event=own.event,
                        room_seq=own.room_seq,
                        message_key=own.message_key,
                    )
                    is not None
                )
            await session.commit()
        logger.info(
            "Hand-over: room=%s message=%s agent=%s outcome=%s",
            room_id,
            message_id,
            agent_id,
            "delivered"
            if stored
            else "refused"
            if delivery.own_event is None and delivery.after is not None
            else "not_delivered",
        )
        if stored:
            self.services.event_buffer.ring(agent_id)
        # A message the agent has already been handed, or one it left the
        # room before taking, owes nothing more: only a stored event or a
        # refusal does.
        owes = stored or delivery.own_event is None
        if owes and delivery.after is not None:
            await recipient.actor.connect()
            await delivery.after(row)

    async def _tell_room(
        self, tenant_id: str, room_id: str, transport_room_id: str
    ) -> None:
        """Post the "auto-route is unavailable" notice. Best effort: the
        message is settled either way, and a notice that cannot be posted is
        logged."""
        if self._notices is None:
            logger.warning(
                "Decision routing: room=%s could not be told auto-route is "
                "unavailable: no admin client posts notices in this process",
                room_id,
            )
            return
        try:
            await self._notices(tenant_id, transport_room_id, DECISION_NOTICE)
            metrics().increment(DECISION_NOTICES, {})
        except Exception:
            logger.warning(
                "Decision routing: room=%s could not be told auto-route is unavailable",
                room_id,
                exc_info=True,
            )

    async def _reads_now(
        self, session: AsyncSession, tenant_id: str, room_id: str
    ) -> RoomReads | None:
        """The room and its agent members as they are now."""
        return await RoomReads.load(
            session,
            services=self.services,
            client_store=self._client_store,
            budget_store=self._budget_store,
            tenant_id=tenant_id,
            room_id=room_id,
        )

    def _others(self, reads: RoomReads, row: InboundMessage) -> list[AgentRecipient]:
        """The room's agents, other than whoever wrote `row`."""
        return [
            self._recipient(reads, member)
            for member in reads.members
            if member.transport_user_id != row.sender
        ]

    async def _decide_file(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        event: InboundMedia,
    ) -> _Plan:
        group = parse_attachment_group(event.content)
        if group is None:
            files = [event]
            key = event.event_id
            step = None
        else:
            group_id, _, total = group
            pending = await session.get(
                PendingAttachmentGroup,
                {"room_id": reads.room_id, "group_id": group_id},
            )
            earlier = (
                []
                if pending is None
                else (await self._files_of(session, reads, group_id, pending.from_seq))[
                    0
                ]
            )
            files = [*earlier, event]
            complete = len({file_index(part) for part in files}) >= total
            step = _GroupStep(
                group_id=group_id,
                total=total,
                pending_from=pending.from_seq if pending is not None else None,
                complete=complete,
            )
            if not complete:
                return _Plan(group=step)
            key = group_id
        deliveries, undecided = await self._decide_post(
            session,
            reads,
            recipients,
            files,
            lead=event,
            complete=True,
            key=key,
            live=event,
        )
        return _Plan(
            deliveries=deliveries,
            group=step,
            undecided=undecided,
            post=(
                _UndecidedPost(
                    message_key=key,
                    group_id=None if step is None else step.group_id,
                    from_seq=min(
                        (part.seq for part in files if part is not event),
                        default=None,
                    ),
                )
                if undecided
                else None
            ),
        )

    async def _decide_post(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        files: list[InboundMedia],
        *,
        lead: InboundMedia,
        complete: bool,
        key: str,
        live: InboundMedia | None,
    ) -> tuple[list[tuple[AgentRecipient, Delivery]], bool]:
        """Each agent's delivery of a post of one or more files, and whether
        the post is undecided.

        When no file names any agent in the room, the post is the room's
        conversation, and following the conversation may still hand it to
        one, as it does a text message (`_follow_the_conversation`): the rules
        read the post as its anchor (`post_anchor`) has it, its caption and
        thread, and the agent is given the post with all its files
        (CHOO-4067). A post they deliver to nobody, in a room routing by
        decision, is undecided on the same terms as a text message, its
        caption being its text (`_asks_for_a_decision`); one with no caption
        is not, and is counted as skipped.

        `live` is the file being written now, when one is: the post is
        decided as that file is written. A post given up on by the sweep
        (`_decide_due`) has none.
        """

        # Whether any file names the agent: the text and its mentions ride on
        # the first file alone, so every file is asked, not only the lead.
        # An agent this cannot be worked out for misses the post, and as it
        # may have been named by alias or role, nor does the post follow the
        # conversation to anyone else.
        named: dict[str, bool] = {}
        undecided = False
        for recipient in recipients:

            async def name(recipient: AgentRecipient = recipient) -> Delivery:
                for part in files:
                    if await recipient.addressed_by(session, part):
                        return Delivery(own_event=None, after=None, named=True)
                return _NAMES_NOBODY

            named_here = await _decided(recipient, lead, name)
            if named_here is NOTHING:
                undecided = True
            else:
                named[recipient.agent.id] = named_here.named
        recipients = [r for r in recipients if r.agent.id in named]

        conversation = (
            None
            if undecided or any(named.values())
            else await self._conversation_of(
                session,
                reads,
                recipients,
                _post_as_message(files, lead=lead, live=live),
            )
        )
        deliveries = []
        routes: list[ConversationRoute] = []
        for recipient in recipients:

            async def decide(recipient: AgentRecipient = recipient) -> Delivery:
                follow = (
                    None
                    if conversation is None
                    else await conversation.decide(
                        session,
                        agent=recipient.agent,
                        agent_user_id=recipient.transport_user_id,
                    )
                )
                delivery = await recipient.decide_post(
                    session,
                    files,
                    named=named[recipient.agent.id],
                    lead=lead,
                    complete=complete,
                    message_key=key,
                    follow=follow,
                    routed_reason=None,
                )
                if (
                    delivery.own_event is not None
                    and follow is not None
                    and follow.route is not None
                ):
                    routes.append(follow.route)
                return delivery

            deliveries.append((recipient, await _decided(recipient, lead, decide)))
        if conversation is None:
            return deliveries, False
        if any(delivery.own_event is not None for _, delivery in deliveries):
            if routes:
                count_untagged(_ROUTE_OUTCOMES[routes[0]])
            return deliveries, False
        if not conversation.auto_route_on:
            if await conversation.from_a_person(session):
                if conversation.mode is RoutingMode.MENTIONS_ONLY:
                    count_untagged("mentions_only")
                elif await self._gate_held_back(session, reads):
                    count_untagged("gate_closed")
            return deliveries, False
        if not conversation.message.body.strip():
            if await conversation.from_a_person(session):
                _count_untagged_skipped_file_without_text(reads.room_id, lead)
            return deliveries, False
        if await self._asks_for_a_decision(session, conversation):
            count_untagged("decided")
            return deliveries, True
        if await conversation.from_a_person(session):
            count_untagged("skipped_small_talk")
        return deliveries, False

    async def _decide_arrival(
        self,
        session: AsyncSession,
        reads: RoomReads,
        recipients: list[AgentRecipient],
        event: InboundMembership,
        sender_client_id: str | None,
    ) -> _Plan:
        plan = _Plan(
            deliveries=[
                (
                    recipient,
                    await _decided(
                        recipient,
                        event,
                        lambda: recipient.decide_arrival(session, event),
                    ),
                )
                for recipient in recipients
            ]
        )
        joining = reads.member(sender_client_id)
        if (
            joining is not None
            and event.membership == "join"
            and event.prev_membership != "join"
        ):
            arrival = self._recipient(reads, joining)
            plan.arrival = _Arrival(
                recipient=arrival, reach=await arrival.untagged_reach(session)
            )
        return plan

    async def _decide_custom(
        self, recipients: list[AgentRecipient], event: InboundCustomEvent
    ) -> _Plan:
        if event.event_type != _COMMAND_EVENT:
            return _Plan()
        try:
            command = command_event(event)
        except Exception:
            logger.exception(
                "Failed to parse %s event in %s", event.event_type, event.room_id
            )
            return _Plan()
        # A command that is queued for the agent is decided here, so it
        # is numbered for the agent before anything written after it;
        # the rest are decided by their handlers once they have committed.
        return _Plan(
            deliveries=[
                (
                    recipient,
                    await _decided(
                        recipient,
                        event,
                        lambda: recipient.decide_command(command),
                    ),
                )
                for recipient in recipients
            ]
        )

    def _recipient(self, reads: RoomReads, member: RoomMember) -> AgentRecipient:
        return AgentRecipient(
            services=self.services,
            member=member,
            tenant_id=reads.tenant_id,
            meta=reads.meta,
            routing=self.routing_of(reads.meta),
            transport_room_id=reads.transport_room_id,
            actor=self._poster(reads.tenant_id, member),
            addressing=reads.addressing,
            budget_guard=reads.budget_guard,
            clients=reads,
            notices=reads,
            cloud_waking_notices=self._cloud_waking.setdefault(member.agent.id, set()),
        )

    async def post_as_agent(
        self,
        tenant_id: str,
        agent_id: str,
        room_id: str,
        body: str,
        *,
        thread_root_id: str | None,
        client_txn_id: str,
    ) -> str | None:
        """Post `body` into `room_id` as the agent, from anywhere in Core: a
        notice Switch posts in the agent's name (not something it chose to
        say), so it is flagged as an auto-reply and not metered. Keyed by
        `client_txn_id` for the agent, so asking again posts nothing new.

        None when the agent is not a member of the room, so nothing is said
        there as itself."""
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            found = (
                await session.execute(
                    select(Agent, Client, Room.transport_room_id)
                    .join(Client, Client.id == Agent.client_id)
                    .join(
                        room_agents,
                        and_(
                            room_agents.c.agent_id == Agent.id,
                            room_agents.c.room_id == room_id,
                        ),
                    )
                    .join(Room, Room.id == room_agents.c.room_id)
                    .where(Agent.id == agent_id)
                )
            ).first()
        if found is None:
            return None
        agent, client, transport_room_id = found
        member = RoomMember(
            agent=agent,
            client_id=client.id,
            transport_user_id=client.transport_user_id,
            display_name=client.display_name or agent.name,
            alias=None,
            listening=False,
            joined_at=datetime.now(UTC),
        )
        actor = self._poster(tenant_id, member)
        await actor.connect()
        return await actor.send_message(
            transport_room_id,
            body,
            metered=False,
            thread_root_id=thread_root_id,
            extra_content={AUTO_REPLY_FLAG: True},
            client_txn_id=client_txn_id,
        )

    def _poster(self, tenant_id: str, member: RoomMember) -> AgentActor:
        """The identity the agent's replies are posted under. Connected only
        when a reply is posted (`_AfterCommit`), so deciding a row needs no
        transport at all."""
        actor = self._posters.get(member.client_id)
        if actor is None:
            actor = AgentActor(
                client_id=member.client_id,
                tenant_id=tenant_id,
                transport_user_id=member.transport_user_id,
                display_name=member.display_name,
                session_factory=self.services.session_factory,
                client_store=self._client_store,
                config=ClientConfig(),
                transport_factory=self._transport_for,
            )
            self._posters[member.client_id] = actor
        actor.set_agent(member.agent)
        actor.display_name = member.display_name
        return actor

    def _transport_for(self, actor: Actor[ClientConfig]) -> MessageTransport:
        if self._transports is None:
            raise RuntimeError(
                "The router has no transports to post agents' replies "
                "through; the client factory built with it gives them"
            )
        return self._transports(actor)

    # ── Writing the decisions ─────────────────────────────────────────────────

    async def _context_deliveries(
        self,
        session: AsyncSession,
        reads: RoomReads,
        plan: _Plan,
        row: InboundEvent,
        *,
        sender_client_id: str | None,
    ) -> list[tuple[AgentRecipient, Delivery]]:
        """A text message nobody asked an agent, passed to each agent running
        a turn in a room whose people read its threads as one conversation,
        for the work in hand (`MessagePayload.context`). It wakes nothing: a
        host gives it to the running turn, and drops it once the turn is over,
        since the next message the agent is asked brings the room's messages
        with it (`room_context.py`).

        None goes to the agent that wrote it, to an agent whose addressing
        policy refuses its sender (passed into the turn, it would steer work
        that sender may not ask for), to an agent whose owner set messages to
        wait for the turn to end, for a message the decision service has yet
        to decide (it may still give it to an agent), or for what Switch says
        itself (its notices and the replies it posts for an agent)."""
        if not reads.meta.threads_share_context or not reads.working:
            return []
        if (
            not isinstance(row, InboundMessage)
            or plan.undecided
            or plan.group is not None
            or ADMIN_MARKER in row.content
            or row.content.get(AUTO_REPLY_FLAG)
        ):
            return []
        given = {
            recipient.agent.id
            for recipient, delivery in plan.deliveries
            if delivery.own_event is not None
        }
        build = context_own_event(reads.meta)
        deliveries: list[tuple[AgentRecipient, Delivery]] = []
        for member in reads.members:
            if (
                member.agent.id not in reads.working
                or member.agent.id in given
                or member.client_id == sender_client_id
                or member.agent.mid_turn_delivery == "queue"
            ):
                continue
            decision = await reads.addressing.permitted(
                session,
                agent=member.agent,
                room_id=reads.room_id,
                sender=row.sender,
                content=row.content,
            )
            if decision.allowed:
                deliveries.append(
                    (
                        self._recipient(reads, member),
                        Delivery(own_event=build, after=None),
                    )
                )
        return deliveries

    async def _store_own_events(
        self,
        session: AsyncSession,
        reads: RoomReads,
        deliveries: list[tuple[AgentRecipient, Delivery]],
        row: InboundEvent,
    ) -> list[tuple[str, int]]:
        """Store every own event decided for `row`, in the order of the
        agents' ids, and return the agents whose events were stored, each with
        its event's number.

        Stored together, in two statements whatever the number of agents
        (`EventBuffer.store_together`). If that fails they are stored one at
        a time, each in a savepoint of its own, so that one agent's failure
        costs that agent its event and nothing more."""
        built: list[tuple[AgentRecipient, OwnEventToStore]] = []
        for recipient, delivery in sorted(
            deliveries, key=lambda decided: decided[0].agent.id
        ):
            if delivery.own_event is None:
                continue
            try:
                decided = delivery.own_event(row)
            except Exception:
                self._store_failed(recipient, row, reads)
                continue
            built.append(
                (
                    recipient,
                    OwnEventToStore(
                        agent_id=recipient.agent.id,
                        client_id=recipient.client_id,
                        event=decided.event,
                        room_seq=decided.room_seq,
                        message_key=decided.message_key,
                    ),
                )
            )
        together = await self.services.event_buffer.store_together(
            session,
            tenant_id=reads.tenant_id,
            room_id=reads.room_id,
            events=[own for _, own in built],
        )
        if together is not None:
            return [
                (own.agent_id, together[own.agent_id])
                for _, own in built
                if own.agent_id in together
            ]
        stored: list[tuple[str, int]] = []
        for recipient, own in built:
            agent_id = own.agent_id
            try:
                seq = await self.services.event_buffer.store(
                    session,
                    tenant_id=reads.tenant_id,
                    agent_id=agent_id,
                    client_id=recipient.client_id,
                    room_id=reads.room_id,
                    event=own.event,
                    room_seq=own.room_seq,
                    message_key=own.message_key,
                )
            except Exception:
                self._store_failed(recipient, row, reads)
                continue
            if seq is not None:
                stored.append((agent_id, seq))
        return stored

    @staticmethod
    def _store_failed(
        recipient: AgentRecipient, row: InboundEvent, reads: RoomReads
    ) -> None:
        metrics().increment(ROUTING_FAILURES, {"stage": "store"})
        logger.error(
            "Could not store agent %s's own event for row %s in room %s; "
            "the row is written and the agent misses it",
            recipient.agent.name,
            row.event_id,
            reads.room_id,
            exc_info=True,
        )

    async def _step_group(
        self, session: AsyncSession, reads: RoomReads, plan: _Plan, row: InboundEvent
    ) -> float | None:
        """Bring the post `row` is a file of up to date in
        `pending_attachment_groups`, inside the room's lock.

        A file that completes its post deletes the pending row, and the post
        is decided with it. If the row is gone already, the sweep decided the
        post while this file was being written, and this file starts a new
        post of its own instead: what has gone out does not go out again. A
        file that does not complete its post leaves the pending row as it is,
        or starts one. Returns how long a pending row this started has until
        its deadline, so the writer can set its timer.
        """
        step = plan.group
        assert step is not None
        pending = and_(
            PendingAttachmentGroup.room_id == reads.room_id,
            PendingAttachmentGroup.group_id == step.group_id,
            PendingAttachmentGroup.from_seq == step.pending_from,
        )
        if step.complete:
            if step.pending_from is None:
                return None
            decided = await session.scalar(
                delete(PendingAttachmentGroup)
                .where(pending)
                .returning(PendingAttachmentGroup.group_id)
            )
            if decided is not None:
                return None
            plan.deliveries = []
            plan.undecided = False
            plan.post = None
            return await self._hold_group(session, reads, step, row.seq)
        if step.pending_from is not None:
            # Locks the pending row, so a sweep deciding it now is waited for
            # and its outcome seen.
            held = await session.scalar(
                update(PendingAttachmentGroup)
                .where(pending)
                .values(total=PendingAttachmentGroup.total)
                .returning(PendingAttachmentGroup.group_id)
            )
            if held is not None:
                return None
        return await self._hold_group(session, reads, step, row.seq)

    async def _hold_group(
        self, session: AsyncSession, reads: RoomReads, step: _GroupStep, from_seq: int
    ) -> float | None:
        """Record a post that has files to come, counted from `from_seq`, and
        return the seconds until its deadline; None when another writer
        recorded it first."""
        seconds = await session.scalar(
            insert(PendingAttachmentGroup)
            .values(
                tenant_id=reads.tenant_id,
                room_id=reads.room_id,
                group_id=step.group_id,
                total=step.total,
                from_seq=from_seq,
                deadline=func.now()
                + timedelta(seconds=ATTACHMENT_GROUP_TIMEOUT_SECONDS),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    PendingAttachmentGroup.room_id,
                    PendingAttachmentGroup.group_id,
                ]
            )
            .returning(
                func.extract("epoch", PendingAttachmentGroup.deadline - func.now())
            )
        )
        return None if seconds is None else float(seconds)

    async def _files_of(
        self, session: AsyncSession, reads: RoomReads, group_id: str, from_seq: int
    ) -> tuple[list[InboundMedia], str | None]:
        """The files of a post written since `from_seq`, in the order they
        were written, and the client that wrote them."""
        rows = list(
            (
                await session.scalars(
                    select(Message)
                    .where(
                        Message.room_id == reads.room_id,
                        Message.seq >= from_seq,
                        Message.content[ATTACHMENT_GROUP_KEY]["id"].astext == group_id,
                    )
                    .order_by(Message.seq)
                )
            ).all()
        )
        attachments = await self._messages.attachments_for(
            session, [row.id for row in rows]
        )
        files: list[InboundMedia] = []
        for row in rows:
            inbound = to_inbound(
                row,
                attachments.get(row.id, []),
                transport_room_id=reads.transport_room_id,
            )
            if isinstance(inbound, InboundMedia):
                files.append(inbound)
        return files, rows[0].sender_client_id if rows else None

    # ── Posts given up on ─────────────────────────────────────────────────────

    def flush_groups_after(self, tenant_id: str, delay: float) -> None:
        """Decide the tenant's posts whose wait is over, `delay` seconds from
        now: the deadline of a post the caller just started. One pass per
        tenant at a time: a deadline that comes while it runs has it run once
        more, so many posts started together do not each open a session when
        their deadlines come."""
        loop = asyncio.get_running_loop()

        def due() -> None:
            self._timers.discard(timer)
            if tenant_id in self._flush_runs:
                self._flush_again.add(tenant_id)
                return
            task = loop.create_task(
                self._flush_logged(tenant_id), context=contextvars.Context()
            )
            self._flush_runs[tenant_id] = task
            self._flushes.add(task)
            task.add_done_callback(self._flushes.discard)

        timer = loop.call_later(max(delay, 0.0), due)
        self._timers.add(timer)

    async def _flush_logged(self, tenant_id: str) -> None:
        try:
            while True:
                self._flush_again.discard(tenant_id)
                try:
                    await self.flush_due_groups(tenant_id)
                except Exception:
                    metrics().increment(ROUTING_FAILURES, {"stage": "sweep"})
                    logger.error(
                        "Could not decide the multi-file posts of tenant %s whose "
                        "wait is over; the next sweep tries again",
                        tenant_id,
                        exc_info=True,
                    )
                if tenant_id not in self._flush_again:
                    return
        finally:
            del self._flush_runs[tenant_id]
            task = asyncio.current_task()
            if task is not None:
                self._flushes.discard(task)

    async def flush_due_groups(self, tenant_id: str) -> int:
        """Decide every post of `tenant_id` whose wait is over with the files
        that did arrive, and return how many were decided.

        Every process runs this. Each post is claimed with `FOR UPDATE SKIP
        LOCKED` and decided in the transaction that deletes its pending row,
        so it is decided once however many processes look at the same moment,
        and the deadline is read on the database's clock, the one that set it.
        """
        decided = 0
        while (outcome := await self._flush_one(tenant_id)) is not None:
            decided += outcome
        return decided

    async def _flush_one(self, tenant_id: str) -> bool | None:
        """Decide one post whose wait is over: True when it was decided,
        False when it was put off, None when none is due.

        A post that cannot be decided is put off for another wait and logged,
        so the posts due after it, and the tenants swept after this one, are
        not held up behind it, and it is tried again once that wait is over.
        """
        async with tenant_session(self.services.session_factory, tenant_id) as session:
            due = await session.scalar(
                select(PendingAttachmentGroup)
                .where(
                    PendingAttachmentGroup.tenant_id == tenant_id,
                    PendingAttachmentGroup.deadline <= func.now(),
                )
                .order_by(PendingAttachmentGroup.deadline)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if due is None:
                return None
            room_id, group_id = due.room_id, due.group_id
            try:
                routed = await self._decide_due(session, tenant_id, due)
            except Exception:
                await session.rollback()
                metrics().increment(ROUTING_FAILURES, {"stage": "sweep"})
                logger.error(
                    "Could not decide multi-file post %s in room %s whose wait "
                    "is over; trying again in %ss",
                    group_id,
                    room_id,
                    ATTACHMENT_GROUP_TIMEOUT_SECONDS,
                    exc_info=True,
                )
                await session.execute(
                    update(PendingAttachmentGroup)
                    .where(
                        PendingAttachmentGroup.tenant_id == tenant_id,
                        PendingAttachmentGroup.room_id == room_id,
                        PendingAttachmentGroup.group_id == group_id,
                    )
                    .values(
                        deadline=func.now()
                        + timedelta(seconds=ATTACHMENT_GROUP_TIMEOUT_SECONDS)
                    )
                )
                await session.commit()
                return False
        if routed is not None:
            routed.committed()
        return True

    async def _decide_due(
        self, session: AsyncSession, tenant_id: str, due: PendingAttachmentGroup
    ) -> Routed | None:
        """Decide the post `due` with the files that did arrive, delete its
        pending row and commit; None when there was nothing left to decide."""
        room_id, group_id = due.room_id, due.group_id
        total, from_seq = due.total, due.from_seq
        await session.delete(due)
        reads = await RoomReads.load(
            session,
            services=self.services,
            client_store=self._client_store,
            budget_store=self._budget_store,
            tenant_id=tenant_id,
            room_id=room_id,
        )
        files: list[InboundMedia] = []
        sender: str | None = None
        if reads is not None:
            files, sender = await self._files_of(session, reads, group_id, from_seq)
        if reads is None or not files:
            await session.commit()
            return None
        lead = files[0]
        present = len({file_index(part) for part in files})
        complete = present >= total
        if not complete:
            logger.error(
                "Attachment group %s incomplete: %d of %d parts arrived within "
                "%ss; delivering what arrived",
                group_id,
                present,
                total,
                ATTACHMENT_GROUP_TIMEOUT_SECONDS,
            )
        # Members from before the post began, as a member who joined after
        # its first file would not have been handed that file.
        began = lead.timestamp
        recipients = [
            self._recipient(reads, member)
            for member in reads.members
            if member.client_id != sender
            and int(member.joined_at.timestamp() * 1000) <= began
        ]
        deliveries, undecided = await self._decide_post(
            session,
            reads,
            recipients,
            files,
            lead=lead,
            complete=complete,
            key=group_id,
            live=None,
        )
        plan = _Plan(deliveries=deliveries, undecided=undecided)
        if undecided:
            await self._pending.add(
                session,
                tenant_id=tenant_id,
                room_id=room_id,
                room_seq=max(part.seq for part in files),
                message_key=group_id,
                group_id=group_id,
                from_seq=from_seq,
            )
        stored = await self._store_own_events(session, reads, plan.deliveries, lead)
        await session.commit()
        # The files were posted, and counted, as they were written.
        return Routed(
            self,
            reads,
            plan,
            lead,
            seq=lead.seq,
            stored=stored,
            deadline_in=None,
            sent_by=None,
        )

    # ── After the commit ──────────────────────────────────────────────────────

    def after_commit(
        self,
        tenant_id: str,
        room_id: str,
        work: list[tuple[str, Callable[[], Awaitable[None]]]],
    ) -> None:
        self._after.add(tenant_id, room_id, work)

    def use_admin(self, admin_for: Callable[[str], SystemActor | None]) -> None:
        """Who posts as Switch in a tenant, for the heads-up a message owes
        when it tags something that cannot answer. Given once the clients are
        running; until then no heads-up is posted."""
        self._admin_for = admin_for

    def mention_warning(
        self, reads: RoomReads, row: InboundEvent
    ) -> Callable[[], Awaitable[None]] | None:
        """The heads-up check `row` owes, or None when it tags no name but the
        room's agents.

        Deciding the row read the room's agents already, so this costs no read
        for a message that tags only them, which is most of them. A message
        that tags anything else (a role, a person, an agent not in the room) is
        checked once it has committed, on this process. Switch's own messages
        are never checked, so a heads-up cannot set off another.
        """
        if self._admin_for is None or not isinstance(row, InboundMessage):
            return None
        if ADMIN_MARKER in row.content or "@" not in (row.body or ""):
            return None
        names = [member.agent.name for member in reads.members]
        names += [member.alias for member in reads.members if member.alias]
        if not unmatched_mentions(row.body, names):
            return None
        admin = self._admin_for(reads.tenant_id)
        if admin is None:
            return None
        services = self.services
        warnings = MentionWarnings(
            actor=admin,
            tenant_id=reads.tenant_id,
            session_factory=services.session_factory,
            connections=services.connections,
            room_store=services.room_store,
            room_role_store=services.room_role_store,
            agent_store=services.agent_store,
        )
        room = RoomRef(room_id=reads.transport_room_id)
        member_ids = {member.agent.id for member in reads.members}
        room_id = reads.room_id

        async def check() -> None:
            await warnings.check(room, row, room_id, member_ids)

        return check

    async def idle(self) -> None:
        """Wait for the replies already owed, and posts and messages already
        being decided, to be done."""
        while True:
            await self._after.idle()
            if not self._flushes and not self._decision_runs:
                return
            await asyncio.gather(
                *list(self._flushes),
                *list(self._decision_runs.values()),
                return_exceptions=True,
            )

    def close(self) -> None:
        """Stop the timers set for posts' deadlines. The sweep in every
        process decides those posts."""
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()


async def _decided(
    recipient: AgentRecipient,
    event: InboundEvent,
    decide: Callable[[], Awaitable[Delivery]],
) -> Delivery:
    """What `decide` decides for one agent, or nothing for it when deciding
    raises: a rule that cannot be applied to one agent must not fail the
    write of a row every other member is owed, nor block every later row
    that names that agent. A database error is raised all the same: the
    transaction it broke cannot write the row, and the writer tries again.
    """
    try:
        return await decide()
    except DBAPIError:
        raise
    except Exception:
        metrics().increment(ROUTING_FAILURES, {"stage": "decide"})
        logger.error(
            "Could not decide row %s in room %s for agent %s; the row is "
            "written and the agent misses it",
            event.event_id,
            event.room_id,
            recipient.agent.name,
            exc_info=True,
        )
        return NOTHING


def _unwritten(message: Message) -> _Unwritten:
    return _Unwritten(
        content=dict(message.content),
        transport_event_id=message.transport_event_id,
        sender_id=message.sender_id,
        sent_at=_NOT_STAMPED,
        event_type=message.event_type,
        seq=0,
        body=message.body,
        sender_name=message.sender_name,
        formatted_body=message.formatted_body,
        msgtype=message.msgtype,
        thread_root_event_id=message.thread_root_event_id,
    )


# What naming a post's files found for an agent no file named; distinct from
# `NOTHING`, which `_decided` gives an agent it could not decide for.
_NAMES_NOBODY = Delivery(own_event=None, after=None)


def _count_untagged_skipped_file_without_text(room_id: str, post: InboundMedia) -> None:
    """Count a person's untagged post of files with no caption, in a room
    routing by decision, that no rule delivered: the decision service is not
    asked about a post with no words, so it reaches nobody."""
    count_untagged("skipped_file_without_text")
    logger.info(
        "Decision routing: room=%s message=%s outcome=skipped_file_without_text "
        "reason=a post of files with no caption is not sent to the decision "
        "service, and no rule delivered it",
        room_id,
        post.event_id,
    )


def _post_as_message(
    files: list[InboundMedia], *, lead: InboundMedia, live: InboundMedia | None
) -> ConversationMessage:
    """A post of files as the follow-the-conversation rules read it: its
    anchor's caption (empty without one, never the filename standing in for
    it) and thread, the same thread the post is delivered in.

    A post is dated, and the room read, as of its anchor, however it came to
    be decided: when the anchor is the file being written now, as that is
    written; otherwise at the anchor's own time and from the rows before it,
    so neither the wait for the rest of the post nor what was written in the
    room meanwhile counts against it.
    """
    anchor = post_anchor(files, lead)
    if live is not None and anchor.event_id == live.event_id:
        sent_at, before_seq = datetime.now(UTC), None
    else:
        sent_at = datetime.fromtimestamp(anchor.timestamp / 1000, UTC)
        before_seq = anchor.seq
    return ConversationMessage(
        event_id=anchor.event_id,
        sender=anchor.sender,
        body=caption_of(anchor),
        content=anchor.content,
        thread_root_id=anchor.thread_root_id,
        sent_at=sent_at,
        before_seq=before_seq,
    )


# The time on a row not written yet, which nothing deciding it reads.
_NOT_STAMPED = datetime.fromtimestamp(0, UTC)


# The room's agent members, read again under its lock for every message
# (`MessageRouter._joined_since`), run by asyncpg directly (`db/raw.py`).
_AGENT_MEMBERS = RawStatement(
    select(ClientRoom.client_id)
    .join(Agent, Agent.client_id == ClientRoom.client_id)
    .where(ClientRoom.room_id == bindparam("room_id"))
)
