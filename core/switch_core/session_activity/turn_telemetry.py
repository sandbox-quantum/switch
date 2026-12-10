"""What a session's turns and requests report to product telemetry.

Counts and closed values only: which family of model a turn ran, how it
ended, how long the person waited, how a request was answered. Never the
text of a turn, a request or an answer, and never an id.

Read on a session of its own, after the report it describes has committed:
an event is never the reason a host's report fails, and an event is never
sent for a report that rolled back.

The family of model a request's turn is running is not on the request, so it
is the one the session's last ended turn ran, remembered here as the turn's
end is reported (`remember_model_family`). A request on a session this process
has seen no turn of yet falls back to the model the agent is set up with, and
to `unknown` for an agent Switch does not manage, whose model it has no record
of.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.admin_messages import AUTO_REPLY_FLAG, SAID_FOR_AGENT_FLAG
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    AgentSessionActivityItem,
    ApprovalRequest,
    Client,
    ExternalUser,
    Message,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.telemetry.agents import placement_of
from switch_core.telemetry.attribution import Attribution, Source, chat_account_key
from switch_core.telemetry.models import UNKNOWN_FAMILY, model_family
from switch_core.telemetry.origins import agent_origins
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import normalise_known_agent_type

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

logger = logging.getLogger(__name__)

TURN_ERROR_KINDS: tuple[str, ...] = (
    "rate_limited",
    "auth",
    "overloaded",
    "too_large",
    "network",
    "other",
)

# The request decisions as the catalogue spells them.
_DECISIONS = {
    "accept": "accept",
    "acceptForSession": "accept_for_session",
    "decline": "decline",
    "cancel": "cancel",
}

# Reads a platform answerer's room identity (mxid) into the Switch account
# that claimed it, or None when none or several did.
PersonLookup = Callable[[AsyncSession, str], Awaitable[str | None]]

# Sessions whose last model family is remembered at once; the oldest go first.
_MAX_REMEMBERED_SESSIONS = 10_000
_families: OrderedDict[tuple[str, str], str] = OrderedDict()


def turn_model_family(models: Sequence[str]) -> str:
    """The family of the first model a turn named, or `default` when it named
    none (the provider ran its default, or the host predates usage)."""
    return model_family(next((model for model in models if model.strip()), None))


def remember_model_family(agent_id: str, session_id: str, family: str) -> None:
    key = (agent_id, session_id)
    _families.pop(key, None)
    _families[key] = family
    while len(_families) > _MAX_REMEMBERED_SESSIONS:
        _families.popitem(last=False)


def forget_model_families() -> None:
    """Drop every remembered family. For tests."""
    _families.clear()


def is_reporting(telemetry: TelemetryService | None) -> bool:
    """Whether events would go anywhere: the reads behind one are skipped
    when they would not."""
    return telemetry is not None and telemetry.enabled


@dataclass(frozen=True)
class _AgentFacts:
    owner_id: str | None
    known_agent_type: str
    client_id: str


async def _agent_facts(db: AsyncSession, agent_id: str) -> _AgentFacts | None:
    agent = await db.get(Agent, agent_id)
    if agent is None:
        return None
    return _AgentFacts(
        owner_id=agent.owner_id,
        known_agent_type=normalise_known_agent_type(agent.metadata_),
        client_id=agent.client_id,
    )


async def _origin(db: AsyncSession, agent_id: str) -> str:
    return (await agent_origins(db, [agent_id]))[agent_id]


async def _session_family(
    db: AsyncSession, tenant_id: str, agent_id: str, session_id: str
) -> str:
    remembered = _families.get((agent_id, session_id))
    if remembered is not None:
        return remembered
    configured = (
        await db.execute(
            select(AgentDefinition.definition["model"].astext).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
    ).one_or_none()
    if configured is None:
        # Not a managed agent, so Switch has no record of its model.
        return UNKNOWN_FAMILY
    return model_family(configured[0])


# ── Turns ─────────────────────────────────────────────────────────────────────


async def report_turn_ended(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    agent_id: str,
    session_id: str,
    turn_id: str,
    status: str,
    models: Sequence[str],
    error_kind: str | None,
    ended_at: datetime,
    source: Source,
) -> None:
    """`turn_ended` for a turn its host just reported ended, as the agent's
    owner's: the turn was their agent working for them, whoever asked."""
    family = turn_model_family(models)
    remember_model_family(agent_id, session_id, family)
    if not is_reporting(telemetry):
        return
    try:
        async with tenant_session(session_factory, tenant_id) as db:
            agent = await _agent_facts(db, agent_id)
            if agent is None:
                return
            turn = await db.get(
                AgentSessionActivityItem,
                (tenant_id, agent_id, session_id, turn_id, TURN_ITEM_ID),
            )
            if turn is None:
                return
            asked = await _asked(db, turn)
            outcome = await _outcome(db, status, turn, asked, agent.client_id)
            steered, queued = await _deliveries(db, agent_id, session_id, turn_id)
            properties: dict[str, str | int | float | bool | None] = {
                "agent_ref": agent_id,
                "known_agent_type": agent.known_agent_type,
                "agent_origin": await _origin(db, agent_id),
                "placement": await placement_of(db, tenant_id, agent_id),
                "model_family": family,
                "outcome": outcome,
                "error_kind": (error_kind or "other") if status == "error" else "none",
                "seconds_since_asked": (
                    None
                    if asked is None
                    else max(0.0, round((ended_at - asked.sent_at).total_seconds(), 3))
                ),
                "steered_count": steered,
                "queued_count": queued,
            }
    except Exception:
        logger.warning(
            "Could not read turn %s of agent %s for telemetry; it is not reported.",
            turn_id,
            agent_id,
            exc_info=True,
        )
        return
    emit_safely_as(
        telemetry,
        "turn_ended",
        # The owner's agent working: theirs, never them being active.
        Attribution(source=source, person=agent.owner_id, on_behalf=True),
        properties,
    )


@dataclass(frozen=True)
class _Asked:
    seq: int
    sent_at: datetime


async def _asked(db: AsyncSession, turn: AgentSessionActivityItem) -> _Asked | None:
    """The room message that started the turn, when the turn names one."""
    if turn.room_id is None or turn.message_id is None:
        return None
    row = (
        await db.execute(
            select(Message.seq, Message.sent_at).where(
                Message.room_id == turn.room_id,
                Message.transport_event_id == turn.message_id,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return _Asked(seq=row.seq, sent_at=row.sent_at)  # type: ignore[arg-type]


async def _outcome(
    db: AsyncSession,
    status: str,
    turn: AgentSessionActivityItem,
    asked: _Asked | None,
    client_id: str,
) -> str:
    """How the turn ended. A completed turn asked from a room `replied` when
    the agent posted there after the message that asked, not counting what
    Switch or its session host posted in its name (the "I finished without
    replying." line among them, `agent_core.is_host_no_reply`); otherwise
    `no_reply`. A turn asked from nowhere in particular (Switch Console's own
    session view) answers in the session, so it `replied`."""
    if status != "completed":
        return status
    if asked is None:
        return "replied"
    posted = await db.scalar(
        select(Message.id)
        .where(
            Message.room_id == turn.room_id,
            Message.seq > asked.seq,
            Message.sender_client_id == client_id,
            Message.event_type == "m.room.message",
            ~Message.content.has_key(SAID_FOR_AGENT_FLAG),
            ~Message.content.has_key(AUTO_REPLY_FLAG),
        )
        .limit(1)
    )
    return "replied" if posted is not None else "no_reply"


async def _deliveries(
    db: AsyncSession, agent_id: str, session_id: str, turn_id: str
) -> tuple[int, int]:
    """Messages steered into the turn while it ran, and whether the turn's
    own message waited behind another (0 or 1)."""
    counts = dict(
        (
            await db.execute(
                select(AgentSessionActivityItem.delivery, func.count())
                .where(
                    AgentSessionActivityItem.agent_id == agent_id,
                    AgentSessionActivityItem.session_id == session_id,
                    AgentSessionActivityItem.turn_id == turn_id,
                    AgentSessionActivityItem.kind == "user-message",
                    AgentSessionActivityItem.delivery.is_not(None),
                )
                .group_by(AgentSessionActivityItem.delivery)
            )
        )
        .tuples()
        .all()
    )
    return counts.get("steered", 0), counts.get("queued", 0)


# ── Requests ──────────────────────────────────────────────────────────────────


async def report_approval_requested(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    row: ApprovalRequest,
    source: Source,
) -> None:
    """`approval_requested`, as the agent's owner's."""
    if not is_reporting(telemetry):
        return
    try:
        async with tenant_session(session_factory, tenant_id) as db:
            agent = await _agent_facts(db, row.agent_id)
            if agent is None:
                return
            properties: dict[str, str | int | float | bool | None] = {
                "kind": row.kind,
                "known_agent_type": agent.known_agent_type,
                "agent_origin": await _origin(db, row.agent_id),
                "model_family": await _session_family(
                    db, tenant_id, row.agent_id, row.session_id
                ),
                "in_room": row.room_id is not None,
            }
    except Exception:
        logger.warning(
            "Could not read request %s of agent %s for telemetry; it is not reported.",
            row.request_id,
            row.agent_id,
            exc_info=True,
        )
        return
    emit_safely_as(
        telemetry,
        "approval_requested",
        Attribution(source=source, person=agent.owner_id, on_behalf=True),
        properties,
    )


@dataclass(frozen=True)
class Settled:
    """How a request stopped waiting, for `approval_answered`.

    `person` is the Switch account it is reported as: whoever answered, or
    the agent's owner for a request nobody answered (None to use the owner).
    `platform_mxid` is a platform answerer's room identity, read into their
    Switch account when their chat account is linked.
    """

    answered_via: str
    source: Source
    person: str | None
    platform_mxid: str | None


def decision_of(row: ApprovalRequest) -> str:
    """The catalogue's `decision` for a settled request."""
    if row.state == "answered":
        if row.kind == "questions":
            return "answered"
        chosen = next(
            (option for option in row.options if option.get("id") == row.answer), None
        )
        if chosen is None:
            raise ValueError(f"Request {row.request_id} was answered with no option.")
        return _DECISIONS[chosen["decision"]]
    if row.state in ("expired", "closed"):
        return row.state
    raise ValueError(f"Request {row.request_id} is {row.state}, not settled.")


async def report_approval_answered(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    row: ApprovalRequest,
    settled: Settled,
    linked_person: PersonLookup | None,
) -> None:
    """`approval_answered`, as the answering person's, or the agent's owner's
    when nobody answered."""
    if not is_reporting(telemetry):
        return
    try:
        async with tenant_session(session_factory, tenant_id) as db:
            agent = await _agent_facts(db, row.agent_id)
            if agent is None:
                return
            person = settled.person
            chat_account = None
            # Nobody answered (it expired, or the session took it back): the
            # owner's, but not something they did.
            on_behalf = False
            if settled.platform_mxid is not None and linked_person is not None:
                person = await linked_person(db, settled.platform_mxid)
                chat_account = await _chat_account_of(db, settled.platform_mxid)
            elif person is None:
                person = agent.owner_id
                on_behalf = True
            properties: dict[str, str | int | float | bool | None] = {
                "kind": row.kind,
                "decision": decision_of(row),
                "answered_via": settled.answered_via,
                "known_agent_type": agent.known_agent_type,
                "model_family": await _session_family(
                    db, tenant_id, row.agent_id, row.session_id
                ),
                "seconds_to_answer": (
                    None
                    if row.state != "answered" or row.answered_at is None
                    else max(
                        0.0,
                        round((row.answered_at - row.created_at).total_seconds(), 3),
                    )
                ),
            }
    except Exception:
        logger.warning(
            "Could not read request %s of agent %s for telemetry; it is not reported.",
            row.request_id,
            row.agent_id,
            exc_info=True,
        )
        return
    emit_safely_as(
        telemetry,
        "approval_answered",
        Attribution(
            source=settled.source,
            person=person,
            chat_account=chat_account,
            on_behalf=on_behalf,
        ),
        properties,
    )


async def _chat_account_of(db: AsyncSession, transport_user_id: str) -> str | None:
    """The telemetry key of the chat account a platform person answered from,
    or None for an identity no chat account stands behind."""
    row = (
        await db.execute(
            select(ExternalUser.bridge_id, ExternalUser.external_user_id)
            .join(Client, Client.id == ExternalUser.client_id)
            .where(Client.transport_user_id == transport_user_id)
            .limit(1)
        )
    ).first()
    return (
        None if row is None else chat_account_key(row.bridge_id, row.external_user_id)
    )
