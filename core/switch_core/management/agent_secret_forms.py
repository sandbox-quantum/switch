"""Answering an agent's secret request in a chat platform's own form.

On a platform that opens one (Slack, Discord), the room's notice of a request
carries an Answer button. Only the agent's owner gets the form; it shows the
name and purpose, and the value typed into it passes through the platform and
Core, which seals it at once to the agent's machine (`grant_from_value`) and
keeps only the envelope. That is weaker than Console, which seals on the
owner's device, and the form says so. A hidden secret needs its MCP server and
header, so it is given in Console only.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_exposure import others_can_address
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    AgentController,
    PendingAgentRequest,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_secret_store import AgentSecretStore
from switch_core.gateway.agent_secrets import sealing_machine
from switch_core.management.agent_secret_requests import (
    KIND,
    SecretRequest,
    owner_requests,
    take_request,
    tell_answer,
)
from switch_core.management.agent_secret_sealing import grant_from_value
from switch_core.ui_spec import UI_ACTION_PREFIX

ANSWER_BUTTON = "secret-answer"
# The press of the Answer button: `button_action` of `answer_card`'s button.
ANSWER_ACTION = f"{UI_ACTION_PREFIX}{ANSWER_BUTTON}"
# What a controller lists in its status when it delivers agent secrets.
AGENT_SECRETS_FEATURE = "agent.secrets"
# Console's words for the same refusal (`CANNOT_DELIVER_SECRETS` in its controller.ts).
CANNOT_DELIVER_SECRETS = (
    "This machine cannot deliver secrets yet: it runs agents as separate users "
    "(cloud machines included). A controller older than agent secrets does not "
    "say it can either; update it."
)
HIDDEN_IN_CONSOLE = (
    "A hidden secret is given in Switch Console, which asks for the MCP server "
    "and header it goes to."
)
GONE = "This request was already answered, or it lapsed."
# Console's words for an expiry (`EXPIRY_NOTE` and `secretWarnings` in its agent-secrets-tab.tsx).
EXPIRY_NOTE = (
    "An expiry only stops Switch delivering it. It does not revoke the key at "
    "its vendor: rotate it there."
)
NEVER_EXPIRES = (
    "This key never expires, and only rotating it at its vendor ends it: prefer "
    "short-lived, narrowly scoped keys."
)
DELIVERIES = {"env": "an environment variable", "file": "a file"}

_STORE = AgentSecretStore()


def answer_card(request_id: str) -> dict[str, Any]:
    """The `ui_spec` card of the Answer button under a request's notice."""
    return {
        "root": "card",
        "elements": {
            "card": {"type": "Card", "props": {}, "children": ["actions"]},
            "actions": {"type": "Actions", "props": {}, "children": ["answer"]},
            "answer": {
                "type": "Button",
                "props": {
                    "id": ANSWER_BUTTON,
                    "label": "Answer",
                    "style": "primary",
                    "value": request_id,
                },
                "children": [],
            },
        },
    }


def warning(platform_name: str) -> str:
    return (
        f"Typing it here sends it through {platform_name} and Switch's server "
        "before it is sealed. Switch Console is the safer way."
    )


async def waiting_request(
    session: AsyncSession, request_id: str
) -> tuple[SecretRequest, Agent] | None:
    """The request `request_id` and the agent that asked, while it waits for
    the agent's owner; None once it was answered or lapsed."""
    owner_id = await session.scalar(
        select(PendingAgentRequest.payload["owner_id"].astext).where(
            PendingAgentRequest.tenant_id == require_tenant_id(),
            PendingAgentRequest.kind == KIND,
            PendingAgentRequest.expires_at > func.now(),
            PendingAgentRequest.payload["request_id"].astext == request_id,
        )
    )
    if owner_id is None:
        return None
    return next(
        (
            (request, agent)
            for request, agent in await owner_requests(session, owner_id)
            if request.request_id == request_id
        ),
        None,
    )


async def consent_warnings(
    session: AsyncSession, agent: Agent, owner: User, name: str
) -> list[str]:
    """What the owner should know before giving `agent` the secret `name`
    as an environment variable or file, as Console warns."""
    label = agent.display_name or agent.name
    secret = await _STORE.get_secret_by_name(session, owner.id, name)
    return [
        f"{label}'s model can read this value and could leak it. A hidden "
        "secret, given in Switch Console, keeps it out of the agent's "
        "environment, its files and the model's context.",
        *(
            [f"Others who can address {label} can ask it to use the secret."]
            if await others_can_address(session, agent)
            else []
        ),
        EXPIRY_NOTE if secret is not None and secret.expires_at else NEVER_EXPIRES,
    ]


async def deliverable_machine(
    session: AsyncSession, agent: Agent, owner: User
) -> AgentController:
    """`sealing_machine`, refused also where its controller does not report
    delivering secrets."""
    controller = await sealing_machine(session, agent, owner)
    if AGENT_SECRETS_FEATURE not in (controller.features or []):
        raise HTTPException(status_code=409, detail=CANNOT_DELIVER_SECRETS)
    return controller


async def answer_from_value(
    session: AsyncSession,
    client_lifecycle: ClientLifecycleService,
    *,
    request: SecretRequest,
    owner: User,
    agent: Agent,
    delivery: str,
    value: str,
) -> bool:
    """Give `agent` the secret `request` asked for, from `value`, as Console
    would: the owner's secret by that name, or a new one noting the request's
    purpose. That exact request is taken first (`take_request`, which a
    decline races for), so the grant and its answer commit together or not
    at all, and a newer request for the same name is left waiting. Then the
    agent is told; returns whether it was. Raises `HTTPException` with the
    reason it is refused, rolled back by the caller; no message holds the
    value. The caller has checked `owner` owns `agent`."""
    if delivery not in DELIVERIES:
        raise HTTPException(
            status_code=422, detail="Choose an environment variable or a file."
        )
    taken = await take_request(session, request.request_id, owner.id)
    if taken is None:
        raise HTTPException(status_code=409, detail=GONE)
    await deliverable_machine(session, agent, owner)
    secret = await _STORE.get_secret_by_name(session, owner.id, request.name)
    if secret is None:
        secret = await _STORE.create_secret(
            session,
            owner_user_id=owner.id,
            name=request.name,
            note=request.purpose,
            expires_at=None,
        )
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=owner.id,
            action=AuditAction.AGENT_SECRET_CREATED,
            target_type="agent_secret",
            target_id=secret.id,
            details={"name": secret.name, "expires_at": None},
        )
    await grant_from_value(
        session,
        client_lifecycle,
        owner=owner,
        agent=agent,
        secret=secret,
        delivery="env" if delivery == "env" else "file",
        hidden_settings=None,
        value=value,
    )
    return await tell_answer(session, client_lifecycle, taken, granted=True)
