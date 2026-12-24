"""An agent asking its owner for a secret, and the owner's answer.

`request_secret` only asks: it never takes or returns a value. A request is
kept in `pending_agent_requests` (kind `secret`, in the room the agent asked
in), one per agent and secret name, case aside, until the owner gives the
secret (`put_secret_grant` takes it) or declines it, or it lapses after
`REQUEST_DAYS`. The room is told only that the agent asked and who can
answer: the name and purpose stay with the owner, in Switch Console and the
audit log. The notice is posted in the thread the agent's turn answers, and
names the owner by their account on the room's platform where they have one,
so it notifies them. The answer reaches the agent as an admin notice
addressed to it alone (`notice_addressed_to`), naming only the request id,
in the notice's thread (`thread_root_id`).
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_display_name import agent_label_with_identifier
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    SECRET_REQUEST_FOR_KEY,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
    AdminMessageType,
)
from switch_core.db.models import (
    Agent,
    PendingAgentRequest,
    Room,
    User,
    require_tenant_id,
)

logger = logging.getLogger(__name__)

KIND = "secret"
REQUEST_DAYS = 7


@dataclass(frozen=True)
class SecretRequest:
    request_id: str
    room_id: str
    agent_id: str
    owner_id: str
    name: str
    purpose: str
    requested_at: datetime
    expires_at: datetime
    # The thread the room was told of it in: where its answer is posted.
    # None for a request told of before Switch kept it, answered at the root.
    thread_root_id: str | None

    def state(self, state: str) -> dict[str, str]:
        """`SECRET_REQUEST_STATE_KEY` on a notice about this request."""
        asked = {"expires_at": self.expires_at.isoformat()} if state == "asked" else {}
        return {
            "request_id": self.request_id,
            "agent_id": self.agent_id,
            "state": state,
            **asked,
        }

    def view(self, agent: Agent) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "agent_id": self.agent_id,
            "agent_name": agent.display_name or agent.name,
            "name": self.name,
            "purpose": self.purpose,
            "requested_at": self.requested_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


def _target(agent_id: str, name: str) -> str:
    return f"{agent_id}\n{name.lower()}"


def _request(
    room_id: str, payload: dict[str, Any], expires_at: datetime
) -> SecretRequest:
    return SecretRequest(
        request_id=payload["request_id"],
        room_id=room_id,
        agent_id=payload["agent_id"],
        owner_id=payload["owner_id"],
        name=payload["name"],
        purpose=payload["purpose"],
        requested_at=datetime.fromisoformat(payload["requested_at"]),
        expires_at=expires_at,
        thread_root_id=payload.get("thread_root_id"),
    )


_RETURNED = (
    PendingAgentRequest.room_id,
    PendingAgentRequest.payload,
    PendingAgentRequest.expires_at,
)


def _live() -> tuple[Any, ...]:
    return (
        PendingAgentRequest.tenant_id == require_tenant_id(),
        PendingAgentRequest.kind == KIND,
        PendingAgentRequest.expires_at > func.now(),
    )


def _asked_of(owner_id: str) -> Any:
    return PendingAgentRequest.payload["owner_id"].astext == owner_id


async def _waiting(
    session: AsyncSession, agent_id: str, name: str, owner_id: str
) -> SecretRequest | None:
    row = (
        await session.execute(
            select(*_RETURNED).where(
                *_live(),
                PendingAgentRequest.target_key == _target(agent_id, name),
                _asked_of(owner_id),
            )
        )
    ).first()
    return None if row is None else _request(*row)


async def ask_request(
    session: AsyncSession,
    *,
    room_id: str,
    agent_id: str,
    owner_id: str,
    name: str,
    purpose: str,
) -> tuple[SecretRequest, bool]:
    """The agent's request of `owner_id` for `name`, case aside, and whether
    `room_id` is to be told of it: this call made it, or moved it here. One
    waiting for the same owner is kept, and moved to `room_id` when it was
    asked in another room, so the room the agent asks in now gets the notice
    and the answer. One that lapsed, or that the agent's previous owner was
    asked, is replaced. A single `INSERT … ON CONFLICT` on the kind's unique
    index, and a move conditional on the room, so two asks at once make one
    request and tell one room."""
    target = _target(agent_id, name)
    for _attempt in range(2):
        now = datetime.now(UTC)
        request_id = secrets.token_urlsafe(9)
        insert = pg_insert(PendingAgentRequest).values(
            tenant_id=require_tenant_id(),
            room_id=room_id,
            kind=KIND,
            target_key=target,
            payload={
                "request_id": request_id,
                "agent_id": agent_id,
                "owner_id": owner_id,
                "name": name,
                "purpose": purpose,
                "requested_at": now.isoformat(),
            },
            expires_at=now + timedelta(days=REQUEST_DAYS),
        )
        row = (
            await session.execute(
                insert.on_conflict_do_update(
                    index_elements=["tenant_id", "kind", "target_key"],
                    index_where=text("kind = 'secret'"),
                    set_={
                        "room_id": insert.excluded.room_id,
                        "payload": insert.excluded.payload,
                        "expires_at": insert.excluded.expires_at,
                        "created_at": func.now(),
                        "lapsed_at": None,
                    },
                    where=(PendingAgentRequest.expires_at <= func.now())
                    | ~_asked_of(owner_id),
                ).returning(*_RETURNED)
            )
        ).first()
        if row is not None:
            return _request(*row), True
        moved = (
            await session.execute(
                update(PendingAgentRequest)
                .where(
                    *_live(),
                    PendingAgentRequest.target_key == target,
                    _asked_of(owner_id),
                    PendingAgentRequest.room_id != room_id,
                )
                .values(room_id=room_id)
                .returning(*_RETURNED)
            )
        ).first()
        if moved is not None:
            return _request(*moved), True
        waiting = await _waiting(session, agent_id, name, owner_id)
        if waiting is not None:
            return waiting, False
    raise RuntimeError(
        f"The request for {name} was answered while it was being asked; ask again."
    )


async def owner_requests(
    session: AsyncSession, owner_id: str
) -> list[tuple[SecretRequest, Agent]]:
    """The requests waiting for `owner_id`: asked of them, by agents they
    still own. Oldest first."""
    rows = await session.execute(
        select(*_RETURNED, Agent)
        .join(
            Agent,
            (Agent.tenant_id == PendingAgentRequest.tenant_id)
            & (Agent.id == PendingAgentRequest.payload["agent_id"].astext),
        )
        .where(*_live(), _asked_of(owner_id), Agent.owner_id == owner_id)
        .order_by(PendingAgentRequest.created_at)
    )
    return [
        (_request(room_id, payload, expires_at), agent)
        for room_id, payload, expires_at, agent in rows.tuples()
    ]


async def take_request(
    session: AsyncSession, request_id: str, owner_id: str
) -> SecretRequest | None:
    """The waiting request `request_id`, asked of `owner_id` by an agent they
    still own, removed by this call; None when there is none, or another
    call answered it first."""
    row = (
        await session.execute(
            delete(PendingAgentRequest)
            .where(
                *_live(),
                PendingAgentRequest.payload["request_id"].astext == request_id,
                _asked_of(owner_id),
                PendingAgentRequest.payload["agent_id"].astext.in_(
                    select(Agent.id).where(
                        Agent.tenant_id == require_tenant_id(),
                        Agent.owner_id == owner_id,
                    )
                ),
            )
            .returning(*_RETURNED)
        )
    ).first()
    return None if row is None else _request(*row)


async def take_request_for(
    session: AsyncSession, agent_id: str, name: str, owner_id: str
) -> SecretRequest | None:
    """The agent's request for `name`, removed now that `owner_id` gave it,
    when this call removed it and it was a live one asked of them. A lapsed
    one, or one the agent's previous owner was asked, is dropped unanswered."""
    row = (
        await session.execute(
            delete(PendingAgentRequest)
            .where(
                PendingAgentRequest.tenant_id == require_tenant_id(),
                PendingAgentRequest.kind == KIND,
                PendingAgentRequest.target_key == _target(agent_id, name),
            )
            .returning(*_RETURNED)
        )
    ).first()
    if row is None:
        return None
    request = _request(*row)
    if request.owner_id != owner_id or request.expires_at <= datetime.now(UTC):
        return None
    return request


ANSWER_IN_CONSOLE = "answer, in Switch Console or the dashboard."
ANSWER_HERE = (
    "answer: press Answer to give it here, or use Switch Console or the dashboard."
)


def requested_text(agent_label: str, owner: str) -> str:
    """What the room is told: who asked and who can answer, nothing private.
    `owner` names the owner as `Approver.tagged` does."""
    return (
        f"{agent_label} asked its owner for a secret. Only {owner} can "
        f"{ANSWER_IN_CONSOLE}"
    )


def with_answer_button(body: str) -> str:
    """`requested_text`'s `body` as told where the notice has an Answer button."""
    if not body.endswith(ANSWER_IN_CONSOLE):
        return body
    return body.removesuffix(ANSWER_IN_CONSOLE) + ANSWER_HERE


def answer_text(request_id: str, granted: bool) -> str:
    """What the agent is told: the request id and the outcome, nothing private."""
    if not granted:
        return f"Your secret request {request_id} was declined; call list_my_secrets."
    return (
        f"Your secret request {request_id} was granted; call list_my_secrets. "
        f"A running session gets it without a restart, as the file "
        f"$SWITCH_SECRETS_DIR/<NAME> by the time list_my_secrets answers, and "
        f"later sessions as the variable or file it was given as. Never ask "
        f"your owner to !reset for it."
    )


def answered_text(agent_label: str, owner_name: str, granted: bool) -> str:
    """What the room is told of the answer in place of `answer_text`: nothing private."""
    return f"{owner_name} {'gave' if granted else 'declined'} the secret {agent_label} asked for."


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
    thread_root_id: str | None,
    addressed_to: str | None,
    asking: str | None,
    state: dict[str, str],
    extra_content: dict[str, object],
) -> str:
    """Post `body` in the room as Switch, in the thread `thread_root_id`
    (None: at the root), addressed to the agent `addressed_to` alone when
    given, or telling the room of the request `asking`, which a platform
    that opens forms draws an Answer button for; `state` is
    `SecretRequest.state`, and `extra_content` rides beside it. Returns the
    notice's event id; raises when it could not be posted."""
    extra: dict[str, object] = {**extra_content, SECRET_REQUEST_STATE_KEY: state}
    if addressed_to is not None:
        # The agent answers nothing on Switch's behalf and no machine is woken.
        extra |= {AUTO_REPLY_FLAG: True, SECRET_REQUEST_FOR_KEY: addressed_to}
    if asking is not None:
        extra[SECRET_REQUEST_KEY] = asking
    posted = await admin_actor(client_lifecycle, require_tenant_id()).send_admin(
        transport_room_id,
        body,
        message_type=AdminMessageType.AGENT_SECRET_REQUEST,
        thread_root_id=thread_root_id,
        extra_content=extra,
    )
    if posted is None:
        raise RuntimeError("The room refused Switch's notice.")
    return posted


async def note_thread(
    session: AsyncSession, request: SecretRequest, thread_root_id: str
) -> None:
    """Keep the thread the room was told of `request` in, for its answer."""
    await session.execute(
        update(PendingAgentRequest)
        .where(
            PendingAgentRequest.tenant_id == require_tenant_id(),
            PendingAgentRequest.kind == KIND,
            PendingAgentRequest.payload["request_id"].astext == request.request_id,
        )
        .values(
            payload=PendingAgentRequest.payload.op("||")(
                func.jsonb_build_object("thread_root_id", thread_root_id)
            )
        )
    )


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
        agent = await session.get(Agent, request.agent_id)
        owner = await session.get(User, request.owner_id)
        if agent is None or owner is None:
            raise RuntimeError("The agent or its owner is gone.")
        brief = answered_text(
            agent_label_with_identifier(agent.display_name, agent.name),
            owner.name,
            granted,
        )
        await post_notice(
            client_lifecycle,
            room.transport_room_id,
            answer_text(request.request_id, granted),
            thread_root_id=request.thread_root_id,
            addressed_to=request.agent_id,
            asking=None,
            state=request.state("granted" if granted else "declined")
            | {"brief": brief},
            extra_content={},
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
