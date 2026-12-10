"""An agent asking its owner for a secret, and the owner's answer.

`request_secret` only asks: it never takes or returns a value. A request is
kept in `pending_agent_requests` (kind `secret`, in the room the agent asked
in), one per agent and secret name, case aside, until the owner gives the
secret (`put_secret_grant` takes it) or declines it, or it lapses after
`REQUEST_DAYS`. The room is told only that the agent asked and who can
answer: the name and purpose stay with the owner, in Switch Console and the
audit log. The answer reaches the agent as an admin notice addressed to it
alone (`notice_addressed_to`), naming only the request id.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    SECRET_REQUEST_FOR_KEY,
    AdminMessageType,
)
from switch_core.db.models import Agent, PendingAgentRequest, Room, require_tenant_id

logger = logging.getLogger(__name__)

KIND = "secret"
REQUEST_DAYS = 7

Wanted = Literal["visible", "hidden"]


@dataclass(frozen=True)
class SecretRequest:
    request_id: str
    room_id: str
    agent_id: str
    owner_id: str
    name: str
    purpose: str
    delivery: Wanted
    requested_at: datetime
    expires_at: datetime

    def view(self, agent: Agent) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "agent_id": self.agent_id,
            "agent_name": agent.display_name or agent.name,
            "name": self.name,
            "purpose": self.purpose,
            "delivery": self.delivery,
            "requested_at": self.requested_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


def _target(agent_id: str, name: str) -> str:
    return f"{agent_id}\n{name.lower()}"


def _request(row: PendingAgentRequest) -> SecretRequest:
    payload = row.payload
    return SecretRequest(
        request_id=payload["request_id"],
        room_id=row.room_id,
        agent_id=payload["agent_id"],
        owner_id=payload["owner_id"],
        name=payload["name"],
        purpose=payload["purpose"],
        delivery=payload["delivery"],
        requested_at=datetime.fromisoformat(payload["requested_at"]),
        expires_at=row.expires_at,
    )


def _live() -> tuple[Any, ...]:
    return (
        PendingAgentRequest.tenant_id == require_tenant_id(),
        PendingAgentRequest.kind == KIND,
        PendingAgentRequest.expires_at > func.now(),
    )


async def waiting_request(
    session: AsyncSession, agent_id: str, name: str
) -> SecretRequest | None:
    """The agent's request for a secret named `name`, case aside, if one waits."""
    row = await session.scalar(
        select(PendingAgentRequest).where(
            *_live(), PendingAgentRequest.target_key == _target(agent_id, name)
        )
    )
    return None if row is None else _request(row)


async def add_request(
    session: AsyncSession,
    *,
    room_id: str,
    agent_id: str,
    owner_id: str,
    name: str,
    purpose: str,
    delivery: Wanted,
) -> SecretRequest:
    """Keep a new request, replacing a lapsed one for the same name. The
    caller has checked none waits (`waiting_request`)."""
    target = _target(agent_id, name)
    await session.execute(
        delete(PendingAgentRequest).where(
            PendingAgentRequest.tenant_id == require_tenant_id(),
            PendingAgentRequest.kind == KIND,
            PendingAgentRequest.target_key == target,
        )
    )
    now = datetime.now(UTC)
    row = PendingAgentRequest(
        room_id=room_id,
        kind=KIND,
        target_key=target,
        payload={
            "request_id": secrets.token_urlsafe(9),
            "agent_id": agent_id,
            "owner_id": owner_id,
            "name": name,
            "purpose": purpose,
            "delivery": delivery,
            "requested_at": now.isoformat(),
        },
        expires_at=now + timedelta(days=REQUEST_DAYS),
    )
    session.add(row)
    await session.flush()
    return _request(row)


async def owner_requests(
    session: AsyncSession, owner_id: str
) -> list[tuple[SecretRequest, Agent]]:
    """The requests waiting for `owner_id`, from agents they still own, oldest first."""
    rows = await session.execute(
        select(PendingAgentRequest, Agent)
        .join(
            Agent,
            (Agent.tenant_id == PendingAgentRequest.tenant_id)
            & (Agent.id == PendingAgentRequest.payload["agent_id"].astext),
        )
        .where(*_live(), Agent.owner_id == owner_id)
        .order_by(PendingAgentRequest.created_at)
    )
    return [(_request(row), agent) for row, agent in rows.tuples()]


async def take_request(
    session: AsyncSession, request_id: str, owner_id: str
) -> SecretRequest | None:
    """The waiting request `request_id` from one of `owner_id`'s agents,
    removed; None when there is none."""
    for request, _agent in await owner_requests(session, owner_id):
        if request.request_id == request_id:
            await _remove(session, request)
            return request
    return None


async def take_request_for(
    session: AsyncSession, agent_id: str, name: str
) -> SecretRequest | None:
    """The agent's waiting request for `name`, removed, now that it has it."""
    request = await waiting_request(session, agent_id, name)
    if request is not None:
        await _remove(session, request)
    return request


async def _remove(session: AsyncSession, request: SecretRequest) -> None:
    await session.execute(
        delete(PendingAgentRequest).where(
            PendingAgentRequest.tenant_id == require_tenant_id(),
            PendingAgentRequest.room_id == request.room_id,
            PendingAgentRequest.kind == KIND,
            PendingAgentRequest.target_key == _target(request.agent_id, request.name),
        )
    )


def requested_text(agent_label: str, owner_name: str) -> str:
    """What the room is told: who asked and who can answer, nothing private."""
    return (
        f"{agent_label} asked its owner for a secret. Only {owner_name} can "
        "answer, in Switch Console."
    )


def answer_text(request_id: str, granted: bool) -> str:
    """What the agent is told: the request id and the outcome, nothing private."""
    return (
        f"Your secret request {request_id} was "
        f"{'granted' if granted else 'declined'}; call list_my_secrets."
    )


def admin_actor(client_lifecycle: Any, tenant_id: str) -> SystemActor:
    """The tenant's admin actor, which posts Switch's notices."""
    admin = next(
        (
            client
            for client in client_lifecycle.get_by_type("admin", tenant_id)
            if isinstance(client, SystemActor)
        ),
        None,
    )
    if admin is None:
        raise RuntimeError(f"No admin client is running for tenant {tenant_id}")
    return admin


async def post_notice(
    client_lifecycle: Any,
    transport_room_id: str,
    body: str,
    *,
    addressed_to: str | None,
) -> None:
    """Post `body` in the room as Switch, addressed to the agent
    `addressed_to` alone when given; raises when it could not be posted."""
    extra: dict[str, object] = {}
    if addressed_to is not None:
        # The agent answers nothing on Switch's behalf and no machine is woken.
        extra = {AUTO_REPLY_FLAG: True, SECRET_REQUEST_FOR_KEY: addressed_to}
    posted = await admin_actor(client_lifecycle, require_tenant_id()).send_admin(
        transport_room_id,
        body,
        message_type=AdminMessageType.AGENT_SECRET_REQUEST,
        thread_root_id=None,
        extra_content=extra,
    )
    if posted is None:
        raise RuntimeError("The room refused Switch's notice.")


async def tell_answer(
    session: AsyncSession,
    client_lifecycle: Any,
    request: SecretRequest,
    granted: bool,
) -> bool:
    """Tell the agent how its owner answered `request`, in the room it asked
    in; whether it was told. The answer stands either way, so a failure is
    logged and reported rather than raised."""
    room = await session.get(Room, request.room_id)
    try:
        if room is None:
            raise RuntimeError(f"Room {request.room_id} is gone.")
        await post_notice(
            client_lifecycle,
            room.transport_room_id,
            answer_text(request.request_id, granted),
            addressed_to=request.agent_id,
        )
    except Exception:
        logger.error(
            "Could not tell agent %s the answer to its secret request %s",
            request.agent_id,
            request.request_id,
            exc_info=True,
        )
        return False
    return True
