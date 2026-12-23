"""Service grants and tokens, and agent secret grants, on the agent routes
(contract §5).

The agent's own key, or a controller access token acting as an agent bound to
it: the bearer middleware has checked the binding, refused a bound agent's own
key, and left the agent in `scope["agent"]` and the controller, if any, in
`scope["controller"]`. Every refusal is in the contract's envelope,
`{"error": {"code", "message", "retryable"}}`.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_secrets.schemas import SecretDeliveriesRequest
from switch_core.bridges.agent.auth import ControllerPrincipal, get_agent_from_scope
from switch_core.bridges.agent.dependencies import get_protocol, get_session
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.connections.broker import (
    FORBIDDEN,
    GRANT_MISSING,
    VALIDATION_ERROR,
    Principal,
    ServiceBroker,
    ServiceError,
    get_service_broker,
)
from switch_core.db.models import Agent
from switch_core.db.stores.agent_secret_store import AgentSecretStore
from switch_core.feature_flags import agent_secrets_enabled

NO_STORE = {"Cache-Control": "no-store"}
SECRETS = AgentSecretStore()


class ServiceRoute(APIRoute):
    """An APIRoute that answers a `ServiceError` in the contract's envelope."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def envelope(request: Request) -> Response:
            try:
                return await handler(request)
            except ServiceError as error:
                return JSONResponse(
                    error.body(), status_code=error.status_code, headers=NO_STORE
                )

        return envelope


router = APIRouter(route_class=ServiceRoute)
# Mounted only with the agent_secrets flag on (`bridges/agent/app.py`).
secrets_router = APIRouter(route_class=ServiceRoute)


def _principal(request: Request) -> Principal:
    controller = request.scope.get("controller")
    if isinstance(controller, ControllerPrincipal):
        return Principal.controller(controller.controller_id, controller.owner_id)
    return Principal.agent_key()


def _require_path_agent(agent: Agent, agent_id: str) -> None:
    if agent.id != agent_id:
        raise ServiceError(
            403,
            FORBIDDEN,
            f"Authenticated as agent {agent.id}, not {agent_id}.",
            retryable=False,
        )


@router.get("/{agent_id}/service-grants")
async def service_grants(
    agent_id: str,
    request: Request,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """The agent's grants and their skills, read when a session starts."""
    _require_path_agent(agent, agent_id)
    return {"grants": await broker.grants_for(session, agent, _principal(request))}


@router.post("/{agent_id}/service-tokens/{service}")
async def service_token(
    agent_id: str,
    service: str,
    request: Request,
    response: Response,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    tool_levels: Annotated[bool, Query()] = False,
    destructive_tiers: Annotated[bool, Query()] = False,
    cli_commands: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """A token for `service`, to use until `use_until`, at most an hour away.
    Each call issues one.

    `expires_in` is the token's remaining life in seconds as Core counts it,
    so the holder can time its cache from when the answer arrived rather than
    compare `expires_at` with a clock of its own. Both are null for a
    credential the owner pasted, which its vendor ends on a date Switch is
    not told: it is used until `use_until`, and asked for again.

    A host that does not send `tool_levels=true` is refused a token for a
    service whose levels follow the vendor's own tool labels (Stripe's). One
    that does not send `cli_commands=true` is refused a token for a service
    whose command-line tool runs only listed commands (Salesforce's).

    `missing_repositories` names, with why, each repository the grant chose
    that the token does not reach now (GitHub's, where the App doesn't).
    `withheld_permissions` names each optional permission of the grant's
    level the token was made with less of, {permission, level, given,
    missing_from, account, url}: GitHub's, where the App does not ask for it
    (`missing_from` "app": `account` owns the App, `url` is its settings
    page) or its installation on `account` has not accepted it
    ("installation": `url` is the installation's settings page); all three
    null where Switch could not read what the App asks for.
    """
    response.headers.update(NO_STORE)
    _require_path_agent(agent, agent_id)
    # `tool_levels` and `destructive_tiers`: the host enforces access levels
    # and Read/Write/Destructive tool classification before calling vendor tools.
    broker.require_level_enforcement(
        service,
        enforces=tool_levels,
        enforces_destructive=destructive_tiers,
    )
    broker.require_command_enforcement(service, enforces=cli_commands)
    token = await broker.issue(session, agent_id, _principal(request), service)
    now = datetime.now(UTC)
    return {
        "token": token.token,
        "expires_at": None
        if token.expires_at is None
        else token.expires_at.isoformat(),
        "expires_in": None
        if token.expires_at is None
        else max(0, int((token.expires_at - now).total_seconds())),
        "use_until": token.use_until.isoformat(),
        "resources": token.resources,
        "grant_revision": token.grant_revision,
        "missing_repositories": token.missing_repositories,
        "withheld_permissions": token.withheld_permissions,
    }


async def _secret_machine(
    session: AsyncSession, agent: Agent, request: Request
) -> str | None:
    """The machine whose sealed secrets the caller may read for the agent:
    the one that runs it now. A controller may read them only as that
    machine, and only for its owner's agent."""
    controller_id = await SECRETS.current_machine(session, agent.id)
    controller = request.scope.get("controller")
    if isinstance(controller, ControllerPrincipal) and (
        controller.owner_id != agent.owner_id
        or controller.controller_id != controller_id
    ):
        raise ServiceError(
            403,
            FORBIDDEN,
            "Only the agent's owner's machine that runs it now reads its secrets.",
            retryable=False,
        )
    return controller_id


@router.get("/{agent_id}/secret-grants")
async def secret_grants(
    agent_id: str,
    request: Request,
    response: Response,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    session: Annotated[AsyncSession, Depends(get_session)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, Any]:
    """The secrets granted to the agent on the machine that runs it now and
    not expired, each sealed to that machine's key, with the scope sealed
    with it. Read when a session starts, and again while it runs. None with
    the agent_secrets flag off: mounted either way, since a controller reads
    it at every session start and would report a refusal as a failure."""
    response.headers.update(NO_STORE)
    _require_path_agent(agent, agent_id)
    if not agent_secrets_enabled(protocol.config.feature_flags):
        return {"grants": []}
    controller_id = await _secret_machine(session, agent, request)
    if controller_id is None or agent.owner_id is None:
        return {"grants": []}
    grants = await SECRETS.live_grants(
        session,
        agent_id=agent.id,
        owner_user_id=agent.owner_id,
        controller_id=controller_id,
    )
    return {
        "grants": [
            {
                "grant_id": grant.id,
                "revision": grant.revision,
                "delivery": grant.delivery,
                "scope": grant.scope,
                "sealed": grant.sealed,
            }
            for grant, _ in grants
        ]
    }


@secrets_router.post("/{agent_id}/secret-deliveries")
async def secret_deliveries(
    agent_id: str,
    body: SecretDeliveriesRequest,
    request: Request,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    """Record that these grants' secrets, at these revisions, were delivered
    into `session_id`. Refused whole when any is not a grant to this agent,
    was replaced since it was read, or was sealed for another machine than
    the one that runs the agent now."""
    _require_path_agent(agent, agent_id)
    controller_id = await _secret_machine(session, agent, request)
    if agent.owner_id is None:
        raise ServiceError(
            403,
            FORBIDDEN,
            f"Agent {agent.id} has no owner to hold secrets.",
            retryable=False,
        )
    given = {delivery.grant_id: delivery.revision for delivery in body.deliveries}
    if len(given) != len(body.deliveries):
        raise ServiceError(
            422,
            VALIDATION_ERROR,
            "A grant is named more than once.",
            retryable=False,
        )
    grants = await SECRETS.agent_grants(session, agent.id, sorted(given))
    foreign = set(given) - {grant.id for grant in grants}
    if foreign:
        raise ServiceError(
            403,
            FORBIDDEN,
            f"Not grants to agent {agent.id}: {', '.join(sorted(foreign))}.",
            retryable=False,
        )
    replaced = sorted(grant.id for grant in grants if grant.revision != given[grant.id])
    if replaced:
        raise ServiceError(
            409,
            GRANT_MISSING,
            f"Grants replaced since they were read: {', '.join(replaced)}. "
            "Read the agent's grants again.",
            retryable=False,
        )
    moved = sorted(grant.id for grant in grants if grant.controller_id != controller_id)
    if moved:
        raise ServiceError(
            403,
            FORBIDDEN,
            f"Grants sealed for another machine than the one that runs agent "
            f"{agent.id} now: {', '.join(moved)}.",
            retryable=False,
        )
    for grant in grants:
        await SECRETS.record_delivery(
            session,
            owner_user_id=agent.owner_id,
            grant=grant,
            revision=given[grant.id],
            session_id=body.session_id,
        )
    await session.commit()
    return {"recorded": len(grants)}
