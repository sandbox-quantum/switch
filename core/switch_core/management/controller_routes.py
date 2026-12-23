"""The routes an agent controller calls, mounted on the agent bridge.

All but two authenticate with a controller access token, which the bearer
middleware verifies and binds (`management/auth.py`); a route whose path
names a controller then requires it to be the token's own. Enrollment and
token exchange carry their secret in the body and resolve their tenant from
it here.

The controller's connection (`/v1/controllers/{id}/connection` and its
socket) is Core's: these routes authenticate and parse, and Core's
`ControllerPresence` and controller stream do the rest. Management only adds its nudges and the first frame's
assignment revision.

Every failure is answered in the contract's error envelope (`errors.py`).
`Switch-Controller-Protocol` is checked when sent, and every response says
which protocol versions this server accepts. Protocol 2 moved the stream and
the beat onto one WebSocket; a protocol 1 controller is refused with 426.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi import (
    Path as PathParam,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import require_box_cluster_here
from switch_core.bridges.agent.auth import ControllerPrincipal
from switch_core.bridges.agent.callctx import switch_url_of
from switch_core.bridges.agent.commands import RESET_NOT_SENT
from switch_core.bridges.agent.dependencies import get_protocol, get_session
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.controller_presence import (
    ConnectionNotLetGoError,
    ControllerConnectionError,
    ControllerRevokedError,
)
from switch_core.bridges.agent.protocol.controller_stream import (
    IDLE,
    IDLE_INTERVAL_SECONDS,
    ControllerFrame,
    controller_event_stream,
)
from switch_core.connections.broker import ServiceBroker, get_service_broker
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import AuditEvent, ServiceTokenIssuance, Tenant
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_blob_store import (
    clear_storage_omissions,
    consume_storage_omissions,
)
from switch_core.delivery.rest_notice import (
    MAX_REST_KEY_LENGTH,
    MAX_STOPPED,
    rest_notice_key,
    rest_notice_text,
)
from switch_core.delivery.restart_notice import (
    MAX_TURN_ID_LENGTH,
    RESTART_NOTICE_TEXT,
    restart_notice_key,
)
from switch_core.management import reason_codes, socket_calls
from switch_core.management.auth import ManagementAuthenticator
from switch_core.management.dependencies import (
    get_authenticator,
    get_controller_principal,
    get_management,
    get_management_session_factory,
    require_controller,
)
from switch_core.management.errors import ManagementError, ManagementRoute, error_body
from switch_core.management.gateway_routes import revoke_controller_tokens
from switch_core.management.schemas import (
    MAX_STATUS_BYTES,
    ControllerConnectionRequest,
    ControllerInfoRequest,
    DefinitionV1,
    EnrollRequest,
    OperationResultRequest,
    ProgressRequest,
    StatusReport,
    TokenRequest,
    wire_time,
)
from switch_core.management.sealed_logins import (
    PutSealedLoginRequest,
    ReplaceSealedLoginRequest,
)
from switch_core.management.service import ManagementService
from switch_core.management.wake_replay import resume_cursors_after_wake
from switch_core.telemetry import emit_safely
from switch_core.telemetry.attribution import attributed

logger = logging.getLogger(__name__)

PROTOCOL_HEADER = "Switch-Controller-Protocol"
PROTOCOL_ACCEPTS_HEADER = "Switch-Controller-Protocol-Accepts"
SUPPORTED_PROTOCOLS = "2-2"
_SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2"})

# How often the server pings a controller's socket. A controller released
# before it learnt to wait three of the server's beats (switch#994) calls its
# socket dead after 10 seconds with nothing on it, pings included, and never
# changes that. At the heartbeat interval of the agent sockets (10 seconds)
# such a controller dropped a healthy socket whenever a ping came a moment
# late, so every few seconds its agents read as connecting. Half of that keeps
# one late ping from costing the socket. The beat's TTL is unchanged.
PING_INTERVAL_SECONDS = 5.0

# The largest frame a controller may send on its socket. A call carries an
# agent operation's arguments as the agent's own HTTP request would, whole
# documents included; 4 MiB holds the largest of them with the frame around
# it. Uvicorn's own limit (16 MiB) covers every socket.
MAX_INBOUND_FRAME_BYTES = 4 * 1024 * 1024
# A controller sends a pong for each ping, 12 a minute, and a call for each
# operation its agents run, with at most `MAX_CALLS_IN_FLIGHT` unanswered.
# 6,000 a minute is a hundred calls a second kept up for the whole minute;
# past it the controller is broken or abusing the socket, and it is closed.
INBOUND_WINDOW_SECONDS = 60.0
MAX_INBOUND_FRAMES_PER_WINDOW = 6000
# Answers waiting for the socket's writer. A controller keeps at most
# `MAX_CALLS_IN_FLIGHT` calls unanswered, so twice that waiting is a
# controller that has stopped reading its socket, and it is closed.
MAX_WAITING_ANSWERS = 2 * socket_calls.MAX_CALLS_IN_FLIGHT
# How long one frame may take to go out before the controller is taken to
# have stopped reading, and its socket is closed.
SEND_TIMEOUT_SECONDS = 30.0

# Close codes for a controller closed for what it sent or failed to read
# (RFC 6455, 7.4.1). It reconnects, as after any drop.
_CLOSE_UNSUPPORTED_DATA = 1003
_CLOSE_POLICY_VIOLATION = 1008
_CLOSE_MESSAGE_TOO_BIG = 1009

# How long a socket reattaching through this process waits for the process
# that held its connection to record the socket going, and how often it reads
# the controller's row again meanwhile. The holder records it as the socket
# goes, in one write, and a controller waits at least a quarter of a second
# before it reattaches; only a holder that is slow to write, or never saw its
# socket go, runs this out, and the controller then opens a new connection.
LET_GO_WAIT_SECONDS = 2.0
LET_GO_POLL_SECONDS = 0.1


class ControllerRoute(ManagementRoute):
    """A management route that also speaks the controller protocol header."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def versioned(request: Request) -> Response:
            requested = request.headers.get(PROTOCOL_HEADER)
            if requested is not None and requested.strip() not in (
                _SUPPORTED_PROTOCOL_VERSIONS
            ):
                response: Response = JSONResponse(
                    error_body(
                        reason_codes.PROTOCOL_UNSUPPORTED,
                        f"Controller protocol {requested!r} is not supported; "
                        f"Switch accepts {SUPPORTED_PROTOCOLS}.",
                        retryable=False,
                    ),
                    status_code=426,
                )
            else:
                response = await handler(request)
            response.headers[PROTOCOL_ACCEPTS_HEADER] = SUPPORTED_PROTOCOLS
            return response

        return versioned


router = APIRouter(route_class=ControllerRoute, tags=["agent management"])

Principal = Annotated[ControllerPrincipal, Depends(get_controller_principal)]
Management = Annotated[ManagementService, Depends(get_management)]
Session = Annotated[AsyncSession, Depends(get_session)]
Protocol = Annotated[AgentCore, Depends(get_protocol)]


def _path_controller(controller_id: str, principal: Principal) -> ControllerPrincipal:
    return require_controller(controller_id, principal)


PathController = Annotated[ControllerPrincipal, Depends(_path_controller)]


# Part of every assignment ETag, so a controller holding an assignment saved
# under an earlier definition format pulls it again rather than being told it
# is unchanged.
ASSIGNMENT_FORMAT = hashlib.sha256(
    json.dumps(DefinitionV1.model_json_schema(), sort_keys=True).encode()
).hexdigest()[:12]


def _etag(
    revision: int,
    skill_pieces: bool,
    compact_at_tokens: bool,
    room_skills: bool = False,
) -> str:
    # Skills as pieces change the assignment's shape, not its revision: a
    # controller that starts taking them must not be told its saved inline
    # assignment is unchanged. Room skills in its index the same way, for one
    # that starts taking those. So does `compactAtTokens`: a controller that
    # upgrades past COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION must not keep the
    # assignment it saved with the key left out.
    shape = (
        ("-p" if skill_pieces else "")
        + ("r" if room_skills else "")
        + ("-c" if compact_at_tokens else "")
    )
    return f'"{ASSIGNMENT_FORMAT}{shape}-{revision}"'


def _etag_matches(
    if_none_match: str | None,
    revision: int,
    skill_pieces: bool,
    compact_at_tokens: bool,
    room_skills: bool = False,
) -> bool:
    if if_none_match is None:
        return False
    for candidate in if_none_match.split(","):
        tag = candidate.strip()
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag == _etag(revision, skill_pieces, compact_at_tokens, room_skills):
            return True
    return False


# ── Public: authenticated by the body ─────────────────────────────────────────


@router.post("/v1/management/controllers/enroll", status_code=201)
async def enroll_controller(
    body: EnrollRequest,
    management: Management,
    authenticator: Annotated[ManagementAuthenticator, Depends(get_authenticator)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_management_session_factory)
    ],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, object]:
    """Spend an enrollment code. `adopted`: the controller took over its
    owner's device on the same machine, account and data folder, which keeps its id and
    agents, rather than adding another (`Management.enroll`). `workspace` names
    the workspace the code belonged to, so a machine enrolled in several keeps
    each controller's data apart."""
    tenant_id = await authenticator.tenant_of_secret(body.proof.code)
    if tenant_id is None:
        raise ManagementError(
            401,
            reason_codes.ENROLLMENT_CODE_INVALID,
            "The enrollment code is invalid, already used, or expired.",
        )
    async with tenant_session(session_factory, tenant_id) as session:
        enrolled = await management.enroll(
            session,
            tenant_id,
            code=body.proof.code,
            description=body.controller,
            public_key=body.public_key,
        )
        workspace_name = await session.scalar(
            select(Tenant.name).where(Tenant.id == tenant_id)
        )
        if enrolled.adopted:
            await revoke_controller_tokens(
                session,
                broker,
                ServiceTokenIssuance.controller_id == enrolled.controller.id,
            )
    # The controller's own request, before it has a credential to say so (read
    # by its shape, its Node user agent would pass for Console's), reported as
    # the device's owner's, as the code was theirs.
    with attributed("agent", person=enrolled.controller.owner_id):
        emit_safely(
            protocol.telemetry,
            "device_enrolled",
            {"kind": enrolled.controller.kind, "adopted": enrolled.adopted},
        )
    return {
        "controller_id": enrolled.controller.id,
        "credential": enrolled.credential,
        "adopted": enrolled.adopted,
        "workspace": {"id": tenant_id, "name": workspace_name},
    }


@router.post("/v1/management/controllers/{controller_id}/token")
async def exchange_token(
    controller_id: str,
    body: TokenRequest,
    management: Management,
    authenticator: Annotated[ManagementAuthenticator, Depends(get_authenticator)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_management_session_factory)
    ],
) -> dict[str, object]:
    """Exchange a credential for an access token. `workspace` names the
    controller's workspace, so a machine enrolled before enroll said so can
    learn it."""
    tenant_id = await authenticator.tenant_of_secret(body.credential)
    if tenant_id is None:
        raise ManagementError(
            401, reason_codes.INVALID_CREDENTIAL, "The credential is not valid."
        )
    async with tenant_session(session_factory, tenant_id) as session:
        access_token, expires_at = await management.exchange_token(
            session,
            tenant_id,
            controller_id=controller_id,
            credential=body.credential,
        )
        workspace_name = await session.scalar(
            select(Tenant.name).where(Tenant.id == tenant_id)
        )
    return {
        "access_token": access_token,
        "expires_at": wire_time(expires_at),
        "workspace": {"id": tenant_id, "name": workspace_name},
    }


# ── Controller access token ───────────────────────────────────────────────────


@router.patch("/v1/management/controllers/{controller_id}")
async def update_controller_info(
    body: ControllerInfoRequest,
    principal: PathController,
    management: Management,
    session: Session,
) -> dict[str, Any]:
    """Rename this machine and/or change its description, as its owner can
    in the gateway. Returns the machine as the owner's list shows it."""
    return await management.update_own_controller(
        session,
        principal,
        {key: getattr(body, key) for key in body.model_fields_set},
    )


@router.get(
    "/v1/management/controllers/{controller_id}/provider-credentials/{provider}"
)
async def get_sealed_login(
    provider: str, principal: PathController, management: Management, session: Session
) -> JSONResponse:
    """The provider login given to this machine, sealed to its own key, or
    404 `provider_login_missing`."""
    return JSONResponse(
        await management.own_sealed_login(session, principal, provider),
        headers={"Cache-Control": "no-store"},
    )


@router.put(
    "/v1/management/controllers/{controller_id}/provider-credentials/{provider}",
    dependencies=[Depends(require_box_cluster_here)],
)
async def replace_sealed_login(
    provider: str,
    body: ReplaceSealedLoginRequest,
    principal: PathController,
    management: Management,
    session: Session,
) -> dict[str, Any]:
    """Keep a login this box's controller renewed itself, sealed to its own
    key, in place of the revision it came from; 409 when Switch holds
    another revision by then."""
    return await management.replace_own_sealed_login(
        session, principal, provider, body.sealed, body.replaces
    )


@router.post("/v1/management/controllers/{controller_id}/credential/rotate")
async def rotate_credential(
    principal: PathController, management: Management, session: Session
) -> dict[str, str]:
    return {"credential": await management.rotate_credential(session, principal)}


@router.get("/v1/management/controllers/{controller_id}/assignment")
async def get_assignment(
    principal: PathController,
    management: Management,
    session: Session,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    clear_storage_omissions(session)
    assignment = await management.assignment(session, principal)
    if consume_storage_omissions(session):
        # A skill was omitted due to a missing or corrupt object in storage.
        # Omit the ETag and never return 304 so the controller re-pulls in full
        # on its next sync and heals once the object is readable again.
        return JSONResponse(assignment)
    revision = assignment["revision"]
    pieces = any("skill_index" in agent["definition"] for agent in assignment["agents"])
    rooms = any(
        "rooms" in agent["definition"].get("skill_index", {})
        for agent in assignment["agents"]
    )
    compact = await management.assignment_takes_compact_at_tokens(session, principal)
    headers = {"ETag": _etag(revision, pieces, compact, rooms)}
    if _etag_matches(if_none_match, revision, pieces, compact, rooms):
        return Response(status_code=304, headers=headers)
    return JSONResponse(assignment, headers=headers)


@router.get(
    "/v1/management/controllers/{controller_id}/agents/{agent_id}/skills/{digest}"
)
async def get_skill_piece(
    agent_id: str,
    digest: Annotated[str, PathParam(pattern=r"^[0-9a-f]{64}$")],
    principal: PathController,
    management: Management,
    session: Session,
) -> Response:
    """One skill as a piece (`skill_delivery`): its files, base64, by digest.

    For a controller that takes skills as pieces: its assignment names each
    agent's skills by digest, and it downloads the ones it lacks here. Only an
    agent placed on this controller, and only a digest that agent is delivered
    now; anything else is 404. A piece's content never changes, so a response
    may be kept.
    """
    clear_storage_omissions(session)
    piece = await management.skill_piece(session, principal, agent_id, digest)
    if piece is None:
        if consume_storage_omissions(session):
            # The skill's stored files can't be read right now: ask again later.
            raise ManagementError(
                503,
                reason_codes.INTERNAL,
                "This skill's files can't be read right now.",
                retryable=True,
            )
        raise ManagementError(
            404,
            reason_codes.NOT_FOUND,
            "No agent of this controller is delivered a skill with that digest.",
        )
    return JSONResponse(
        {
            "name": piece.name,
            "digest": piece.digest,
            "files": [
                {"path": path, "bytes": base64.b64encode(data).decode("ascii")}
                for path, data in sorted(piece.files.items())
            ],
        },
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.put("/v1/management/controllers/{controller_id}/status")
async def put_status(
    request: Request,
    report: StatusReport,
    principal: PathController,
    management: Management,
    session: Session,
) -> dict[str, Any]:
    if len(await request.body()) > MAX_STATUS_BYTES:
        raise ManagementError(
            413,
            reason_codes.VALIDATION_ERROR,
            f"A status report may be at most {MAX_STATUS_BYTES} bytes.",
        )
    return await management.record_status(session, principal, report)


class RestartNoticeRequest(BaseModel):
    """Where a turn the box's restart cut off was asked: the room, the thread
    if any, and the turn. The text is Core's, not the controller's."""

    model_config = ConfigDict(extra="forbid")
    room_id: str = Field(min_length=1, max_length=200)
    thread_id: str | None = Field(default=None, min_length=1, max_length=200)
    # It goes into the sender's key and the audit record: plain characters only.
    turn_id: str = Field(
        min_length=1, max_length=MAX_TURN_ID_LENGTH, pattern=r"^[A-Za-z0-9:_-]+$"
    )


@router.post(
    "/v1/management/controllers/{controller_id}/agents/{agent_id}/restart-notice",
    # Box notices: without a box cluster, as if absent (404).
    dependencies=[Depends(require_box_cluster_here)],
)
async def post_restart_notice(
    agent_id: str,
    request: RestartNoticeRequest,
    principal: PathController,
    management: Management,
    protocol: Protocol,
    session: Session,
) -> dict[str, str]:
    """Tell a room, as the agent, that its host restarted mid-turn.

    Only for an agent bound to this controller, only in a room the agent may
    post in, and only Core's fixed text. Posted under `restart:<turn_id>` for
    the agent, so a retry whose answer was lost, or a later start, returns the
    first notice instead of posting a second.
    """
    if not await management.controls_agent(session, principal, agent_id):
        raise ManagementError(
            404, reason_codes.NOT_FOUND, "No agent of this controller has that id."
        )
    try:
        sent = await protocol.send_message(
            agent_id,
            request.room_id,
            RESTART_NOTICE_TEXT,
            request.thread_id,
            client_txn_id=restart_notice_key(request.turn_id),
        )
        event_id = sent.event_id
    except PermissionError as exc:
        raise ManagementError(403, reason_codes.FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise ManagementError(
            409, reason_codes.VALIDATION_ERROR, str(exc), retryable=True
        ) from exc
    # Every notice Switch posts in an agent's name is on the tenant's record,
    # retries included (the key makes them one message, not one event); a
    # retry that returned an earlier notice says so.
    deduplicated = await _already_audited(
        session,
        principal.tenant_id,
        agent_id,
        AuditAction.AGENT_RESTART_NOTICE_POSTED,
        event_id,
    )
    await record_audit_event(
        session,
        tenant_id=principal.tenant_id,
        actor_user_id=None,
        action=AuditAction.AGENT_RESTART_NOTICE_POSTED,
        target_type="agent",
        target_id=agent_id,
        details={
            "by": "controller",
            "controller_id": principal.controller_id,
            "room_id": request.room_id,
            "thread_id": request.thread_id,
            "turn_id": request.turn_id,
            "event_id": event_id,
            **({"deduplicated": True} if deduplicated else {}),
        },
    )
    await session.commit()
    return {"event_id": event_id}


async def _already_audited(
    session: AsyncSession,
    tenant_id: str,
    agent_id: str,
    action: AuditAction,
    event_id: str,
) -> bool:
    """Whether a notice posted as `agent_id` under `action` already recorded
    `event_id`: a keyed retry got the first notice back instead of a new one."""
    found = await session.scalar(
        select(AuditEvent.id)
        .where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.target_type == "agent",
            AuditEvent.target_id == agent_id,
            AuditEvent.action == action,
            AuditEvent.details["event_id"].astext == event_id,
        )
        .limit(1)
    )
    return found is not None


class RestNoticeRequest(BaseModel):
    """Where the agent's first message after a rest came from, the wake's
    key, and how many of its background processes were stopped as it went to
    rest. A count only: the text is Core's, not the controller's."""

    model_config = ConfigDict(extra="forbid")
    room_id: str = Field(min_length=1, max_length=200)
    thread_id: str | None = Field(default=None, min_length=1, max_length=200)
    # It goes into the sender's key and the audit record: plain characters only.
    key: str = Field(
        min_length=1, max_length=MAX_REST_KEY_LENGTH, pattern=r"^[A-Za-z0-9:_-]+$"
    )
    stopped: int = Field(ge=1, le=MAX_STOPPED, strict=True)


@router.post(
    "/v1/management/controllers/{controller_id}/agents/{agent_id}/rest-notice",
    dependencies=[Depends(require_box_cluster_here)],
)
async def post_rest_notice(
    agent_id: str,
    request: RestNoticeRequest,
    principal: PathController,
    management: Management,
    protocol: Protocol,
    session: Session,
) -> dict[str, str]:
    """Tell a room, as the agent, that background processes it left running
    were stopped when it went to rest.

    The same rules as the restart notice: only for an agent bound to this
    controller, only in a room the agent may post in, and only Core's fixed
    text. Posted under `rest:<key>` for the agent, so a retry whose answer
    was lost returns the first notice instead of posting a second.
    """
    if not await management.controls_agent(session, principal, agent_id):
        raise ManagementError(
            404, reason_codes.NOT_FOUND, "No agent of this controller has that id."
        )
    try:
        sent = await protocol.send_message(
            agent_id,
            request.room_id,
            rest_notice_text(request.stopped),
            request.thread_id,
            client_txn_id=rest_notice_key(request.key),
        )
        event_id = sent.event_id
    except PermissionError as exc:
        raise ManagementError(403, reason_codes.FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise ManagementError(
            409, reason_codes.VALIDATION_ERROR, str(exc), retryable=True
        ) from exc
    # A row for every attempt, retries included, the same as the restart
    # notice; one whose key returned an earlier notice says so.
    deduplicated = await _already_audited(
        session,
        principal.tenant_id,
        agent_id,
        AuditAction.AGENT_REST_NOTICE_POSTED,
        event_id,
    )
    await record_audit_event(
        session,
        tenant_id=principal.tenant_id,
        actor_user_id=None,
        action=AuditAction.AGENT_REST_NOTICE_POSTED,
        target_type="agent",
        target_id=agent_id,
        details={
            "by": "controller",
            "controller_id": principal.controller_id,
            "room_id": request.room_id,
            "thread_id": request.thread_id,
            "key": request.key,
            "stopped": request.stopped,
            "event_id": event_id,
            **({"deduplicated": True} if deduplicated else {}),
        },
    )
    await session.commit()
    return {"event_id": event_id}


class ResetRefusedRequest(BaseModel):
    """Where a `!reset` the box could not hand to any session was typed: the
    room, its thread if any, and the command. The text is Core's."""

    model_config = ConfigDict(extra="forbid")
    room_id: str = Field(min_length=1, max_length=200)
    thread_id: str | None = Field(default=None, min_length=1, max_length=200)
    # It goes into the sender's key and the audit record: plain characters only.
    command_id: str = Field(
        min_length=1, max_length=MAX_TURN_ID_LENGTH, pattern=r"^[A-Za-z0-9:_-]+$"
    )


@router.post(
    "/v1/management/controllers/{controller_id}/agents/{agent_id}/reset-refused",
    dependencies=[Depends(require_box_cluster_here)],
)
async def post_reset_refused(
    agent_id: str,
    request: ResetRefusedRequest,
    principal: PathController,
    management: Management,
    protocol: Protocol,
    session: Session,
) -> dict[str, str]:
    """Tell a room, as the agent, that its `!reset` could not be done.

    Core relays a controller's agent's reset without saying "Resetting my
    session", leaving the box to say how it went. Where the box has no
    session to say it as (no agent host running, or none working in that
    room), it asks here. As for the restart line: only for an agent bound to
    this controller, only where the agent may post, only Core's fixed text,
    keyed `reset-refused:<command_id>`, so asking again posts nothing new.
    """
    if not await management.controls_agent(session, principal, agent_id):
        raise ManagementError(
            404, reason_codes.NOT_FOUND, "No agent of this controller has that id."
        )
    try:
        sent = await protocol.send_message(
            agent_id,
            request.room_id,
            RESET_NOT_SENT,
            request.thread_id,
            client_txn_id=f"reset-refused:{request.command_id}",
        )
        event_id = sent.event_id
    except PermissionError as exc:
        raise ManagementError(403, reason_codes.FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise ManagementError(
            409, reason_codes.VALIDATION_ERROR, str(exc), retryable=True
        ) from exc
    await record_audit_event(
        session,
        tenant_id=principal.tenant_id,
        actor_user_id=None,
        action=AuditAction.AGENT_RESET_REFUSED_POSTED,
        target_type="agent",
        target_id=agent_id,
        details={
            "by": "controller",
            "controller_id": principal.controller_id,
            "room_id": request.room_id,
            "thread_id": request.thread_id,
            "command_id": request.command_id,
            "event_id": event_id,
        },
    )
    await session.commit()
    return {"event_id": event_id}


@router.get("/v1/management/controllers/{controller_id}/operations")
async def list_operations(
    principal: PathController,
    management: Management,
    session: Session,
    state: str = "pending",
) -> dict[str, list[dict[str, Any]]]:
    if state != "pending":
        raise ManagementError(
            422,
            reason_codes.VALIDATION_ERROR,
            "Only state=pending can be listed by a controller.",
        )
    return {"operations": await management.offered_operations(session, principal)}


@router.post("/v1/management/operations/{operation_id}/claim")
async def claim_operation(
    operation_id: str, principal: Principal, management: Management, session: Session
) -> dict[str, Any]:
    return await management.claim_operation(session, principal, operation_id)


@router.post("/v1/management/operations/{operation_id}/progress", status_code=204)
async def operation_progress(
    operation_id: str,
    principal: Principal,
    management: Management,
    session: Session,
    body: ProgressRequest | None = None,
) -> Response:
    """Renews the lease and records the report. 204, or 200 `{input}` with
    what the owner sent the operation since, handed over once."""
    given = await management.renew_operation(
        session,
        principal,
        operation_id,
        body.model_dump(exclude_none=True) if body is not None else None,
    )
    if given is None:
        return Response(status_code=204)
    return JSONResponse({"input": given}, headers={"Cache-Control": "no-store"})


@router.put("/v1/management/operations/{operation_id}/provider-login")
async def keep_browser_login(
    operation_id: str,
    body: PutSealedLoginRequest,
    principal: Principal,
    management: Management,
    session: Session,
) -> dict[str, Any]:
    """Keep the login a browser sign-in this controller holds ended with,
    sealed to its own key, as one its owner gave it."""
    return await management.keep_browser_login(
        session, principal, operation_id, body.sealed
    )


@router.post("/v1/management/operations/{operation_id}/result", status_code=204)
async def operation_result(
    operation_id: str,
    body: OperationResultRequest,
    principal: Principal,
    management: Management,
    session: Session,
) -> Response:
    refusal = body.refusal()
    if refusal is not None:
        await management.complete_operation(
            session,
            principal,
            operation_id,
            {
                "outcome": "failed",
                "error": {
                    "code": reason_codes.VALIDATION_ERROR,
                    "message": f"Switch refused the controller's result: {refusal}",
                },
            },
        )
        raise ManagementError(413, reason_codes.VALIDATION_ERROR, refusal)
    await management.complete_operation(session, principal, operation_id, body.stored())
    return Response(status_code=204)


# ── The controller's stream ──────────────────────────────────────────────────


def _connection_refusal(exc: ControllerConnectionError) -> ManagementError:
    status = {
        reason_codes.UNKNOWN_CONNECTION: 404,
        reason_codes.CONTROLLER_REVOKED: 401,
    }.get(exc.code, 409)
    return ManagementError(status, exc.code, str(exc))


def _rooms_reader(protocol: AgentCore) -> Callable[[str], Awaitable[set[str]]]:
    async def rooms_of(agent_id: str) -> set[str]:
        rooms = await protocol.list_rooms(agent_id, include_archived=True)
        return {room.id for room in rooms}

    return rooms_of


@router.post("/v1/controllers/{controller_id}/connection", status_code=201)
async def open_connection(
    body: ControllerConnectionRequest,
    principal: PathController,
    protocol: Protocol,
    management: Management,
    session: Session,
) -> dict[str, Any]:
    """Open the controller's connection, taking over any it had.

    The agents bound to it are attached on the stream, each from its cursor
    here; the response names them. Opening again is a takeover: the earlier
    connection's socket ends with `taken_over`, and its beats are refused,
    whichever process held it. The connection is recorded before the answer,
    so its socket can attach through any process.
    """
    presence = protocol.connections.controllers
    resume_cursors = body.resume_cursors()
    if presence.is_revoked(principal.controller_id):
        raise _connection_refusal(ControllerRevokedError(principal.controller_id))
    # A cloud machine's controller with no cursor for an agent gets what
    # arrived while it was down, such as the message that woke it (v2 only).
    resume_cursors = await resume_cursors_after_wake(
        session,
        protocol.event_buffer,
        tenant_id=principal.tenant_id,
        controller_id=principal.controller_id,
        resume_cursors=resume_cursors,
        now=datetime.now(UTC),
    )
    # Recorded before it is held: a read of the row in between would find the
    # connection this one replaces still named there, and close this one.
    identity = presence.new_connection()
    connection_id, generation = identity
    await management.record_opened(
        session,
        principal,
        connection_id=connection_id,
        generation=generation,
        resume_cursors=resume_cursors,
    )
    try:
        conn = presence.open(
            controller_id=principal.controller_id,
            tenant_id=principal.tenant_id,
            resume_cursors=resume_cursors,
            identity=identity,
        )
    except ControllerConnectionError as exc:
        raise _connection_refusal(exc) from exc
    logger.debug(
        "Controller %s opened connection %s (client=%s version=%s)",
        principal.controller_id,
        conn.id,
        body.client or "unknown",
        body.client_version or "unknown",
    )
    return {
        "connection_id": conn.id,
        "generation": conn.generation,
        "heartbeat_interval_s": PING_INTERVAL_SECONDS,
        "agents": sorted(presence.agents_of(principal.controller_id)),
    }


async def attach_stream(
    *,
    principal: ControllerPrincipal,
    management: ManagementService,
    protocol: AgentCore,
    session_factory: async_sessionmaker[AsyncSession],
    connection_id: str,
    generation: int,
) -> AsyncGenerator[ControllerFrame]:
    """Attach the stream to an open connection: its agents' events and the
    management nudges, starting with `connection_state`.

    The nudge subscription is taken before the first frame is built, so a
    change that commits while the stream is opening is still delivered.
    Raises the refusal when the connection cannot take a stream.
    """
    presence = protocol.connections.controllers
    nudges = management.notifier.subscribe(principal.controller_id)
    loop = asyncio.get_running_loop()
    let_go_by = loop.time() + LET_GO_WAIT_SECONDS
    try:
        while True:
            try:
                async with tenant_session(
                    session_factory, principal.tenant_id
                ) as session:
                    # Wherever it was opened or last held: decided on the
                    # controller's row, which says whether it is still the
                    # one the controller opened last.
                    conn = await management.hold_connection(
                        session, principal, connection_id, generation
                    )
                    state = await management.connection_state(session, principal)
                break
            except ConnectionNotLetGoError:
                # Waited out of the session, so the wait holds no connection
                # to the database.
                if loop.time() >= let_go_by:
                    raise
                await asyncio.sleep(LET_GO_POLL_SECONDS)
        # Attached once nothing more is awaited, and refused if the connection
        # stopped being the controller's current one while the reads above
        # waited.
        token = presence.attach_stream(conn)
    except ControllerConnectionError as exc:
        nudges.close()
        raise _connection_refusal(exc) from exc
    except BaseException:
        nudges.close()
        raise
    opening = {
        **state,
        "connection_id": conn.id,
        "generation": conn.generation,
        "heartbeat_interval_s": PING_INTERVAL_SECONDS,
        # The socket takes its agents' operations as calls (`socket_calls`).
        "calls": socket_calls.calls_offered(),
    }
    return controller_event_stream(
        conn=conn,
        stream_token=token,
        presence=presence,
        buffer=protocol.event_buffer,
        approvals=protocol.approval_outcomes,
        nudges=nudges,
        opening=opening,
        rooms_of=_rooms_reader(protocol),
        idle_seconds=IDLE_INTERVAL_SECONDS,
    )


async def record_beat(
    *,
    principal: ControllerPrincipal,
    protocol: AgentCore,
    connection_id: str,
    generation: int,
    cursors: Any,
) -> list[str]:
    """Keep the controller, and so every agent on it, live; confirm cursors.

    A pong on the socket, every heartbeat interval; `HEARTBEAT_TTL_SECONDS`
    without one and its agents are not live. The cursors confirmed here are where a
    stream reattached to this connection resumes each agent. Raises the
    presence's refusal: `taken_over` once another connection has replaced
    this one, terminal for the client, and `no_stream` or
    `unknown_connection` when the connection has to be opened again.

    `cursors` is the pong's own `cursors`, `{agent_id: n}`, read only for
    the agents bound to this controller.
    """
    presence = protocol.connections.controllers
    conn = presence.beat(principal.controller_id, connection_id, generation)
    agents = presence.agents_of(principal.controller_id)
    for agent_id, cursor in _bound_cursors(cursors, agents).items():
        binding = presence.binding(agent_id)
        if agent_id not in agents or binding is None:
            continue
        sent = conn.sent_cursors.get(agent_id)
        if sent is None:
            continue
        # The controller reports how far it has read each agent's own events.
        # It cannot have read further than this connection has sent it. A
        # larger number comes from another history, a database restored from a
        # backup or another server, and keeping it would make the next stream
        # on this connection resume past events the agent never received. The
        # bound is kept in memory, so a beat costs no database query.
        presence.resume_from(conn, agent_id, min(cursor, sent))
    return sorted(agents)


def _refused(error: ManagementError) -> dict[str, Any]:
    """The frame a refused socket gets before it closes with 4000 + status,
    as the bearer middleware sends its own refusals."""
    return {
        "event": "refused",
        "data": {
            "status": error.status_code,
            "detail": {"code": error.code, "message": error.message},
        },
    }


def _bound_cursors(raw: Any, agents: set[str]) -> dict[str, int]:
    """The cursors a pong names for the controller's own agents. Only those
    are read, however many entries the pong carries."""
    if not isinstance(raw, dict):
        return {}
    cursors: dict[str, int] = {}
    for agent_id in agents:
        cursor = raw.get(agent_id)
        if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0:
            cursors[agent_id] = cursor
    return cursors


@router.websocket("/v1/controllers/{controller_id}/connection/ws")
async def connection_socket(
    websocket: WebSocket,
    controller_id: str,
    management: Management,
    protocol: Protocol,
    authenticator: Annotated[ManagementAuthenticator, Depends(get_authenticator)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_management_session_factory)
    ],
    connection_id: str,
    generation: int,
) -> None:
    """The controller's one connection: its agents' events and the management
    nudges down, its heartbeat and its agents' calls up, on one WebSocket.

    Attaches to a connection opened with `POST .../connection`. Frames are
    JSON `{"event", "data"}`, the events the stream carries. The server sends
    `{"event": "ping"}` every `PING_INTERVAL_SECONDS` and the controller answers
    `{"type": "pong", "cursors": {agent_id: n}}`, which is its beat. A
    `{"type": "call", ...}` runs one of its agents' operations and is answered
    with a `call.result` frame (`socket_calls`). A refused attach is a
    `refused` frame, then a close with 4000 plus the status; a refused beat is
    an `evicted` frame naming why, then a close. A controller that sends a
    frame over `MAX_INBOUND_FRAME_BYTES`, more than
    `MAX_INBOUND_FRAMES_PER_WINDOW` in a window, or what is not JSON, or one
    that stops reading its socket, is closed with a close code and reason
    saying which, and reconnects.
    """
    await websocket.accept()
    try:
        principal = _socket_principal(websocket, controller_id)
        frames = await attach_stream(
            principal=principal,
            management=management,
            protocol=protocol,
            session_factory=session_factory,
            connection_id=connection_id,
            generation=generation,
        )
    except ManagementError as error:
        try:
            await websocket.send_json(_refused(error))
            await websocket.close(code=4000 + error.status_code)
        except WebSocketDisconnect:
            # The controller hung up before hearing why; it reattaches anyway.
            pass
        return

    outbox = _Outbox(_SOCKET_OUTBOX, MAX_WAITING_ANSWERS)
    pump = asyncio.create_task(_pump(frames, outbox))
    receiver = asyncio.create_task(
        _receive(
            websocket,
            principal=principal,
            protocol=protocol,
            authenticator=authenticator,
            connection_id=connection_id,
            generation=generation,
            outbox=outbox,
        )
    )
    # The writer below waits on the outbox, up to the next ping. A controller
    # that goes, or a refused beat, wakes it at once: until the stream is let
    # go, its connection reads as held here, and the controller reattaching
    # through another process in the meantime is refused and opens a new one.
    receiver.add_done_callback(lambda _: outbox.wake())
    loop = asyncio.get_running_loop()
    next_ping = loop.time() + PING_INTERVAL_SECONDS
    close_code, close_reason = 1000, None
    try:
        # One writer: frames, call answers and pings all go out from this loop.
        while not pump.done() or not outbox.empty():
            if receiver.done():
                ended = receiver.result()
                if isinstance(ended, _Misbehaved):
                    close_code, close_reason = ended.code, ended.reason
                elif ended is not None:
                    await _send(
                        websocket,
                        {
                            "event": "evicted",
                            "data": {"code": ended.code, "reason": str(ended)},
                        },
                    )
                return
            if outbox.overflowed:
                close_code, close_reason = (
                    _CLOSE_POLICY_VIOLATION,
                    f"left more than {MAX_WAITING_ANSWERS} call answers unread",
                )
                return
            frame = await outbox.get(timeout=max(0.0, next_ping - loop.time()))
            if frame is not None and frame is not IDLE:
                await _send(websocket, frame)
            if loop.time() >= next_ping:
                await _send(websocket, {"event": "ping", "data": {}})
                next_ping = loop.time() + PING_INTERVAL_SECONDS
    except _SendStalled:
        close_code, close_reason = (
            _CLOSE_POLICY_VIOLATION,
            f"did not read a frame within {SEND_TIMEOUT_SECONDS:g} seconds",
        )
        return
    except WebSocketDisconnect:
        return
    except RuntimeError:
        # The server closed the socket under us (uvicorn does on shutdown).
        return
    finally:
        pump.cancel()
        receiver.cancel()
        failure = pump.exception() if pump.done() and not pump.cancelled() else None
        # Cancelling only asks the pump to stop. Waiting for it means the
        # stream has detached from the connection, and the ledger has been
        # told the socket went, before this returns.
        await asyncio.wait((pump, receiver))
        if failure is not None:
            logger.error(
                "Controller %s connection %s: delivery failed, closing its socket",
                principal.controller_id,
                connection_id,
                exc_info=failure,
            )
            close_code, close_reason = 1011, None
        elif close_reason is not None:
            logger.warning(
                "Controller %s connection %s: closing its socket, as it %s",
                principal.controller_id,
                connection_id,
                close_reason,
            )
        try:
            async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                await websocket.close(code=close_code, reason=close_reason)
        except RuntimeError:
            pass  # the client closed it first
        except TimeoutError:
            logger.warning(
                "Controller %s connection %s: its socket did not take the close "
                "within %g seconds",
                principal.controller_id,
                connection_id,
                SEND_TIMEOUT_SECONDS,
            )


class _SendStalled(Exception):
    """A frame did not go out within `SEND_TIMEOUT_SECONDS`."""


async def _send(websocket: WebSocket, frame: dict[str, Any]) -> None:
    try:
        async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
            await websocket.send_json(frame)
    except TimeoutError:
        raise _SendStalled from None


@dataclass(frozen=True)
class _Misbehaved:
    """A controller closed for what it sent on its socket: the close code,
    and why."""

    code: int
    reason: str


# Frames buffered between the stream and the socket.
_SOCKET_OUTBOX = 64


class _Outbox:
    """What the socket's one writer sends next.

    The stream's frames wait here, at most `size` of them, so the stream is
    read only as fast as the socket takes them. A call's answer never waits
    for room, and goes out before any frame still waiting, so a backlog of
    events does not hold a call up. More than `answers` of them waiting is a
    controller that has stopped reading: the outbox is then `overflowed`, and
    the writer closes the socket.
    """

    def __init__(self, size: int, answers: int) -> None:
        self._size = size
        self._answers_max = answers
        self.overflowed = False
        self._frames: deque[ControllerFrame] = deque()
        self._answers: deque[ControllerFrame] = deque()
        self._waiting = asyncio.Event()
        self._room = asyncio.Event()
        self._room.set()

    def empty(self) -> bool:
        return not self._frames and not self._answers

    async def put_frame(self, frame: ControllerFrame) -> None:
        while len(self._frames) >= self._size:
            self._room.clear()
            await self._room.wait()
        self._frames.append(frame)
        self._waiting.set()

    def put_answer(self, answer: ControllerFrame) -> None:
        if len(self._answers) >= self._answers_max:
            self.overflowed = True
        else:
            self._answers.append(answer)
        self._waiting.set()

    def wake(self) -> None:
        """End a `get` that is waiting, with nothing to send."""
        self._waiting.set()

    async def get(self, timeout: float) -> ControllerFrame | None:
        """The next frame to send, or None once `timeout` passes with none or
        the writer is woken (`wake`) with none."""
        if self.empty():
            self._waiting.clear()
            try:
                await asyncio.wait_for(self._waiting.wait(), timeout)
            except TimeoutError:
                return None
        if self._answers:
            return self._answers.popleft()
        if not self._frames:
            return None
        frame = self._frames.popleft()
        self._room.set()
        return frame


def _socket_principal(websocket: WebSocket, controller_id: str) -> ControllerPrincipal:
    """The controller the bearer middleware authenticated, checked against the
    path and the protocol it declares, as the HTTP routes check theirs."""
    requested = websocket.headers.get(PROTOCOL_HEADER)
    if requested is not None and requested.strip() not in _SUPPORTED_PROTOCOL_VERSIONS:
        raise ManagementError(
            426,
            reason_codes.PROTOCOL_UNSUPPORTED,
            f"Controller protocol {requested!r} is not supported; "
            f"Switch accepts {SUPPORTED_PROTOCOLS}.",
        )
    return require_controller(controller_id, get_controller_principal(websocket))


async def _pump(frames: AsyncGenerator[ControllerFrame], outbox: _Outbox) -> None:
    # Closed here: cancelled while waiting on the outbox, the stream would
    # otherwise detach only when the generator is garbage collected.
    try:
        async for frame in frames:
            await outbox.put_frame(frame)
    finally:
        await frames.aclose()


async def _receive(
    websocket: WebSocket,
    *,
    principal: ControllerPrincipal,
    protocol: AgentCore,
    authenticator: ManagementAuthenticator,
    connection_id: str,
    generation: int,
    outbox: _Outbox,
) -> ControllerConnectionError | _Misbehaved | None:
    """Turn each pong into a beat and start answering each call, until the
    controller goes, a beat is refused, or the controller sends what no
    controller should. Returns the refusal, so the socket can say which before
    it closes; `_Misbehaved` for a frame over the size limit, one that is not
    JSON text, or more frames than the window allows; None when the controller
    simply went away."""
    loop = asyncio.get_running_loop()
    frames: deque[float] = deque()
    while True:
        try:
            received = await websocket.receive()
        except RuntimeError:
            return None
        if received["type"] == "websocket.disconnect":
            return None
        text = received.get("text")
        raw = text if text is not None else received.get("bytes") or b""
        if _frame_bytes(raw) > MAX_INBOUND_FRAME_BYTES:
            return _Misbehaved(
                _CLOSE_MESSAGE_TOO_BIG,
                f"sent a frame over {MAX_INBOUND_FRAME_BYTES} bytes",
            )
        if text is None:
            return _Misbehaved(_CLOSE_UNSUPPORTED_DATA, "sent a binary frame")
        now = loop.time()
        frames.append(now)
        while frames[0] <= now - INBOUND_WINDOW_SECONDS:
            frames.popleft()
        if len(frames) > MAX_INBOUND_FRAMES_PER_WINDOW:
            return _Misbehaved(
                _CLOSE_POLICY_VIOLATION,
                f"sent more than {MAX_INBOUND_FRAMES_PER_WINDOW} frames in "
                f"{INBOUND_WINDOW_SECONDS:g} seconds",
            )
        try:
            message = json.loads(text)
        except ValueError:
            return _Misbehaved(_CLOSE_UNSUPPORTED_DATA, "sent a frame that is not JSON")
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == socket_calls.CALL:
            _start_call(
                message,
                outbox=outbox,
                principal=principal,
                protocol=protocol,
                authenticator=authenticator,
                switch_url=switch_url_of(websocket.url.scheme, websocket.url.netloc),
            )
            continue
        if kind != "pong":
            continue
        try:
            await record_beat(
                principal=principal,
                protocol=protocol,
                connection_id=connection_id,
                generation=generation,
                cursors=message.get("cursors"),
            )
        except ControllerConnectionError as refusal:
            return refusal


def _frame_bytes(frame: str | bytes) -> int:
    """The frame's size in bytes, or a lower bound once that is over the limit
    (a character is at least one byte), so an oversized frame is never encoded
    just to be measured."""
    if isinstance(frame, bytes) or len(frame) > MAX_INBOUND_FRAME_BYTES:
        return len(frame)
    return len(frame.encode())


# Every call still running, by the controller that sent it, whatever socket
# it came on: a call outlives its socket when the controller goes before it
# is answered, and still counts against the controller's calls in flight on
# the socket it opens next. The event loop keeps only a weak reference to a
# task, so this one is what keeps it running.
_running_calls: dict[str, set[asyncio.Task[None]]] = {}


def _start_call(
    message: dict[str, Any],
    *,
    outbox: _Outbox,
    principal: ControllerPrincipal,
    protocol: AgentCore,
    authenticator: ManagementAuthenticator,
    switch_url: str,
) -> None:
    """Answer a call from a task of its own, so that a slow call holds up
    neither the others nor the beat."""
    id_ = socket_calls.call_id(message)
    if id_ is None:
        logger.warning(
            "Controller %s sent a call with no id to answer it by; dropped it",
            principal.controller_id,
        )
        return
    controller_id = principal.controller_id
    in_flight = _running_calls.setdefault(controller_id, set())
    if len(in_flight) >= socket_calls.MAX_CALLS_IN_FLIGHT:
        outbox.put_answer(socket_calls.capacity_exceeded(id_))
        return

    async def run() -> None:
        outbox.put_answer(
            await socket_calls.answer(
                message,
                id_,
                principal=principal,
                protocol=protocol,
                authenticator=authenticator,
                switch_url=switch_url,
            )
        )

    task = asyncio.create_task(run())
    in_flight.add(task)

    def finished(done: asyncio.Task[None]) -> None:
        in_flight.discard(done)
        if not in_flight and _running_calls.get(controller_id) is in_flight:
            del _running_calls[controller_id]

    task.add_done_callback(finished)
