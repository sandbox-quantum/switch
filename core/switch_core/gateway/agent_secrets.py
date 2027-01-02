"""A person's own secrets, and their grants to that person's agents.

Everything here is the secret's owner's alone: someone else's secret, or a
grant to someone else's agent, answers 404 as a missing one does. Core never
sees a value: the owner's client seals it to the machine that runs the agent
(`agent_secrets/schemas.py`), and Core checks the envelope names that
machine's key and the scope names this grant before keeping it. The owner's
own call takes effect at once.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_secrets.requests import (
    owner_requests,
    take_request,
    take_request_for,
    tell_answer,
)
from switch_core.agent_secrets.schemas import (
    CreateSecretRequest,
    Delivery,
    PutSecretGrantRequest,
    SealedSecret,
    SecretExpiryRequest,
    SecretNoteRequest,
    SecretScopeError,
    secret_name_problem,
    validate_scope,
)
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentSecret,
    AgentSecretDelivery,
    AgentSecretGrant,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_secret_store import AgentSecretStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import get_client_lifecycle, get_session
from switch_core.sealed_envelope import key_id

router = APIRouter()
STORE = AgentSecretStore()

CurrentUser = Annotated[User, Depends(get_current_user)]
Session = Annotated[AsyncSession, Depends(get_session)]
ClientLifecycle = Annotated[ClientLifecycleService, Depends(get_client_lifecycle)]


def _grant_view(grant: AgentSecretGrant) -> dict[str, Any]:
    """A grant without its sealed value."""
    return {
        "grant_id": grant.id,
        "agent_id": grant.agent_id,
        "controller_id": grant.controller_id,
        "delivery": grant.delivery,
        "revision": grant.revision,
        "scope": grant.scope,
        "created_at": grant.created_at.isoformat(),
        "updated_at": grant.updated_at.isoformat(),
    }


def _secret_view(secret: AgentSecret, grants: list[AgentSecretGrant]) -> dict[str, Any]:
    return {
        "id": secret.id,
        "name": secret.name,
        "note": secret.note,
        "expires_at": None
        if secret.expires_at is None
        else secret.expires_at.isoformat(),
        "created_at": secret.created_at.isoformat(),
        "updated_at": secret.updated_at.isoformat(),
        "grants": [_grant_view(grant) for grant in grants],
    }


def _delivery_view(
    delivery: AgentSecretDelivery, room_id: str | None
) -> dict[str, Any]:
    return {
        "id": delivery.id,
        "agent_id": delivery.agent_id,
        "controller_id": delivery.controller_id,
        "secret_id": delivery.secret_id,
        "secret_name": delivery.secret_name,
        "grant_revision": delivery.grant_revision,
        "session_id": delivery.session_id,
        "room_id": room_id,
        "delivered_at": delivery.delivered_at.isoformat(),
    }


async def _owned_secret(
    session: AsyncSession, secret_id: str, user: User
) -> AgentSecret:
    secret = await STORE.get_secret(session, secret_id)
    if secret is None or secret.owner_user_id != user.id:
        raise HTTPException(status_code=404, detail="Secret not found.")
    return secret


async def _owned_agent(session: AsyncSession, agent_id: str, user: User) -> Agent:
    agent = await session.scalar(
        select(Agent).where(
            Agent.tenant_id == require_tenant_id(), Agent.id == agent_id
        )
    )
    if agent is None or agent.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Agent not found.")
    return agent


async def _audit(
    session: AsyncSession,
    user: User,
    action: AuditAction,
    secret: AgentSecret,
    details: dict[str, Any],
) -> None:
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=action,
        target_type="agent_secret",
        target_id=secret.id,
        details={"name": secret.name, **details},
    )


@router.get("/agent-secrets")
async def list_secrets(user: CurrentUser, session: Session) -> dict[str, Any]:
    """The caller's secrets, each with its grants; never a value."""
    secrets = await STORE.list_secrets(session, user.id)
    grants = await STORE.list_grants(session, [secret.id for secret in secrets])
    return {
        "secrets": [
            _secret_view(secret, [g for g in grants if g.secret_id == secret.id])
            for secret in secrets
        ]
    }


@router.get("/agent-secrets/requests")
async def list_secret_requests(user: CurrentUser, session: Session) -> dict[str, Any]:
    """The secrets the caller's agents asked for that wait for an answer,
    oldest first. Giving one (`put_secret_grant`) answers it."""
    return {
        "requests": [
            request.view(agent)
            for request, agent in await owner_requests(session, user.id)
        ]
    }


@router.post("/agent-secrets/requests/{request_id}/decline")
async def decline_secret_request(
    request_id: str,
    user: CurrentUser,
    session: Session,
    client_lifecycle: ClientLifecycle,
) -> dict[str, Any]:
    """Decline a secret one of the caller's agents asked for, and tell it so."""
    request = await take_request(session, request_id, user.id)
    if request is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "No such request is waiting for you: it was already answered, it "
                "lapsed, or it is not yours to answer."
            ),
        )
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.AGENT_SECRET_DECLINED,
        target_type="agent",
        target_id=request.agent_id,
        details={"request_id": request.request_id, "name": request.name},
    )
    await session.commit()
    return {
        "agent_told": await tell_answer(
            session, client_lifecycle, request, granted=False
        )
    }


@router.get("/agent-secrets/deliveries")
async def list_deliveries(
    user: CurrentUser,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
) -> dict[str, Any]:
    """Which of the caller's secrets machines delivered into which agent
    sessions, newest first."""
    deliveries = await STORE.list_deliveries(
        session, user.id, limit=limit, offset=offset
    )
    return {
        "deliveries": [
            _delivery_view(delivery, room_id) for delivery, room_id in deliveries
        ]
    }


@router.post("/agent-secrets", status_code=201)
async def create_secret(
    body: CreateSecretRequest, user: CurrentUser, session: Session
) -> dict[str, Any]:
    """Name a secret. Its value is given with each grant, sealed."""
    problem = secret_name_problem(body.name)
    if problem:
        raise HTTPException(
            status_code=422, detail=f"The name '{body.name}' {problem}."
        )
    if await STORE.get_secret_by_name(session, user.id, body.name) is not None:
        raise HTTPException(
            status_code=409, detail=f"You already have a secret named {body.name}."
        )
    secret = await STORE.create_secret(
        session,
        owner_user_id=user.id,
        name=body.name,
        note=body.note,
        expires_at=body.expires_at,
    )
    await _audit(
        session,
        user,
        AuditAction.AGENT_SECRET_CREATED,
        secret,
        {
            "expires_at": None
            if secret.expires_at is None
            else secret.expires_at.isoformat()
        },
    )
    await session.commit()
    return {"secret": _secret_view(secret, [])}


@router.put("/agent-secrets/{secret_id}/note")
async def set_secret_note(
    secret_id: str, body: SecretNoteRequest, user: CurrentUser, session: Session
) -> dict[str, Any]:
    secret = await _owned_secret(session, secret_id, user)
    secret.note = body.note
    await _audit(
        session, user, AuditAction.AGENT_SECRET_UPDATED, secret, {"changed": "note"}
    )
    await session.commit()
    await session.refresh(secret)
    return {
        "secret": _secret_view(secret, await STORE.list_grants(session, [secret.id]))
    }


@router.put("/agent-secrets/{secret_id}/expiry")
async def set_secret_expiry(
    secret_id: str, body: SecretExpiryRequest, user: CurrentUser, session: Session
) -> dict[str, Any]:
    """Change when the secret expires. The expiry is sealed into every grant,
    so a change revokes them all: each must be given again."""
    secret = await _owned_secret(session, secret_id, user)
    revoked = 0
    if secret.expires_at != body.expires_at:
        revoked = await STORE.delete_grants_of(session, secret.id)
        secret.expires_at = body.expires_at
        await _audit(
            session,
            user,
            AuditAction.AGENT_SECRET_UPDATED,
            secret,
            {
                "changed": "expires_at",
                "expires_at": None
                if body.expires_at is None
                else body.expires_at.isoformat(),
                "revoked_grants": revoked,
            },
        )
    await session.commit()
    await session.refresh(secret)
    return {
        "secret": _secret_view(secret, await STORE.list_grants(session, [secret.id])),
        "revoked_grants": revoked,
        "message": (
            f"The expiry is sealed into each grant, so {revoked} grant"
            f"{'' if revoked == 1 else 's'} of {secret.name} {'was' if revoked == 1 else 'were'} "
            "revoked, and running sessions that hold it are ended within about 30 seconds. "
            "Give it to each agent again."
            if revoked
            else None
        ),
    }


@router.delete("/agent-secrets/{secret_id}")
async def delete_secret(
    secret_id: str, user: CurrentUser, session: Session
) -> dict[str, Any]:
    """Delete the secret and every grant of it."""
    secret = await _owned_secret(session, secret_id, user)
    revoked = len(await STORE.list_grants(session, [secret.id]))
    await _audit(
        session,
        user,
        AuditAction.AGENT_SECRET_DELETED,
        secret,
        {"revoked_grants": revoked},
    )
    await STORE.delete_secret(session, secret.id)
    await session.commit()
    return {"revoked_grants": revoked}


@router.put("/agent-secrets/{secret_id}/grants/{agent_id}")
async def put_secret_grant(
    secret_id: str,
    agent_id: str,
    body: PutSecretGrantRequest,
    user: CurrentUser,
    session: Session,
    client_lifecycle: ClientLifecycle,
) -> dict[str, Any]:
    """Give the secret to one of the caller's agents on the machine that runs
    it now, sealed by the caller's client to that machine's key for the scope
    sent with it. Replaces any grant of it the agent has, and answers the
    agent's waiting request for it."""
    secret = await _owned_secret(session, secret_id, user)
    agent = await _owned_agent(session, agent_id, user)
    controller = await sealing_machine(session, agent, user)
    return await give_secret(
        session,
        client_lifecycle,
        user=user,
        secret=secret,
        agent=agent,
        controller=controller,
        delivery=body.delivery,
        scope=body.scope,
        sealed=body.sealed,
    )


async def sealing_machine(
    session: AsyncSession, agent: Agent, user: User
) -> AgentController:
    """The caller's machine that runs `agent` now, whose key a secret for it
    is sealed to; refused with the reason when there is none to seal to."""
    controller_id = await STORE.current_machine(session, agent.id)
    if controller_id is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{agent.display_name or agent.name} runs on no machine of yours, so "
                "there is no key to seal a secret to."
            ),
        )
    controller = await session.get(AgentController, controller_id)
    if controller is None or controller.owner_id != user.id:
        raise HTTPException(
            status_code=409,
            detail=f"{agent.display_name or agent.name} runs on a machine that is not yours.",
        )
    if controller.revoked_at is not None:
        raise HTTPException(
            status_code=409,
            detail="The agent's machine was removed; it can take no secret.",
        )
    if controller.public_key is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "The agent's machine has no key to seal a secret to yet. Update its "
                "controller, which registers one when it next runs."
            ),
        )
    return controller


async def give_secret(
    session: AsyncSession,
    client_lifecycle: ClientLifecycleService,
    *,
    user: User,
    secret: AgentSecret,
    agent: Agent,
    controller: AgentController,
    delivery: Delivery,
    scope: dict[str, Any],
    sealed: SealedSecret,
) -> dict[str, Any]:
    """Keep the grant of `secret` to `agent`, sealed to `controller`'s key
    for `scope`, and commit; then tell the agent, when it asked for it, that
    its request was granted. Refused with the reason when the envelope or the
    scope does not fit."""
    assert controller.public_key is not None
    if sealed.key_id != key_id(controller.public_key["key"]):
        raise HTTPException(
            status_code=409,
            detail=(
                "The secret was sealed to a key the agent's machine no longer has. "
                "Seal it again to the key the machine shows now."
            ),
        )
    try:
        checked = validate_scope(scope)
    except SecretScopeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    mismatch = _scope_mismatch(
        scope_values=checked.model_dump(),
        secret=secret,
        agent=agent,
        controller_id=controller.id,
        delivery=delivery,
    )
    if mismatch:
        raise HTTPException(status_code=422, detail=mismatch)
    try:
        grant = await STORE.put_grant(
            session,
            secret=secret,
            agent_id=agent.id,
            controller_id=controller.id,
            delivery=delivery,
            scope=scope,
            sealed=sealed.model_dump(),
            granted_by=user.id,
        )
    except IntegrityError:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{agent.display_name or agent.name} already has another secret named "
                f"{secret.name}, or one that differs from it only in case. Rename one "
                "of them: an agent's secrets need names that differ by more than case."
            ),
        ) from None
    request = await take_request_for(session, agent.id, secret.name, user.id)
    await _audit(
        session,
        user,
        AuditAction.AGENT_SECRET_GRANTED,
        secret,
        {
            "agent_id": agent.id,
            "controller_id": controller.id,
            "delivery": delivery,
            "revision": grant.revision,
            "request_id": None if request is None else request.request_id,
        },
    )
    await session.commit()
    answered = None
    if request is not None:
        answered = {
            "request_id": request.request_id,
            "agent_told": await tell_answer(
                session, client_lifecycle, request, granted=True
            ),
        }
    return {"grant": _grant_view(grant), "answered_request": answered}


def _scope_mismatch(
    *,
    scope_values: dict[str, Any],
    secret: AgentSecret,
    agent: Agent,
    controller_id: str,
    delivery: str,
) -> str | None:
    """How the scope differs from the grant it was sent for, or None."""
    expected = {
        "controllerId": controller_id,
        "agentId": agent.id,
        "secretId": secret.id,
        "name": secret.name,
        "delivery": delivery,
    }
    for field, value in expected.items():
        if scope_values[field] != value:
            return f"The scope's {field} is '{scope_values[field]}', not '{value}'."
    expires = scope_values["expiresAt"]
    if (
        None if expires is None else datetime.fromisoformat(expires)
    ) != secret.expires_at:
        return (
            f"The scope's expiresAt is {expires}, but the secret expires at "
            f"{None if secret.expires_at is None else secret.expires_at.isoformat()}."
        )
    return None


@router.delete("/agent-secrets/{secret_id}/grants/{agent_id}")
async def delete_secret_grant(
    secret_id: str, agent_id: str, user: CurrentUser, session: Session
) -> dict[str, Any]:
    """Take the secret back from the agent. Its running sessions that hold it
    are ended within about 30 seconds (child processes or copies the agent
    made may remain); the next one is refused it."""
    secret = await _owned_secret(session, secret_id, user)
    agent = await _owned_agent(session, agent_id, user)
    grant = await STORE.get_grant(session, secret.id, agent.id)
    if grant is None:
        raise HTTPException(status_code=404, detail="No such grant.")
    await STORE.delete_grant(session, secret.id, agent.id)
    await _audit(
        session,
        user,
        AuditAction.AGENT_SECRET_REVOKED,
        secret,
        {
            "agent_id": agent.id,
            "controller_id": grant.controller_id,
            "revision": grant.revision,
        },
    )
    await session.commit()
    return {"ok": True}
