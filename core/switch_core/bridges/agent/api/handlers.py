from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from collections.abc import AsyncGenerator
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, cast

from fastapi import (
    APIRouter,
    Depends,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from switch_core.body_limit import PartTooLarge, PostTooLarge, read_parts
from switch_core.box_cluster import box_cluster_on
from switch_core.bridges.agent.api.schemas import (
    BulkRegisterResult,
    ConnectionPlacementsRequest,
    ConnectionRenewRequest,
    ConnectionSubscribeRequest,
    EventResponse,
    FeatureFlagInfo,
    FeatureFlagListResponse,
    HistoryMessage,
    HistoryResponse,
    ParticipantInfo,
    ParticipantsResponse,
    RegisterAgentRequest,
    RegisterAgentResponse,
    RegisterKnownAgentBulkRequest,
    RegisterKnownAgentBulkResponse,
    RegisterKnownAgentRequest,
    ReportEventsRequest,
    RuntimeStateRequest,
    SendMessageRequest,
    StatusRequest,
    TypingRequest,
    UpdateAgentRequest,
)
from switch_core.bridges.agent.auth import (
    get_agent_from_scope,
)
from switch_core.bridges.agent.dependencies import (
    get_api_key_store,
    get_config,
    get_protocol,
    get_session,
)
from switch_core.bridges.agent.long_polls import held_long_poll
from switch_core.bridges.agent.protocol import positions
from switch_core.bridges.agent.protocol.agent_connections import (
    HEARTBEAT_INTERVAL_SECONDS,
    MAX_ID_LENGTH,
    AgentConnection,
    ClientDeclaration,
    Closure,
    ConnectionError_,
    DeliveryFilter,
    ProtocolVersionError,
    RoomOccupiedError,
    Scope,
    SupersededControlError,
    SupersededReattachError,
    UnfencedControlError,
    UnknownConnectionError,
    evicted_session_warning,
)
from switch_core.bridges.agent.protocol.agent_core import AgentCore, AgentExistsError
from switch_core.bridges.agent.protocol.event_buffer import (
    TICKET_FLOOR,
    Reader,
    transient_failure,
)
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS, Position
from switch_core.bridges.agent.protocol.stream import (
    KEEPALIVE,
    Frame,
    encode_ws,
    event_frames,
)
from switch_core.bridges.agent.protocol.types import ReportRefused
from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_KEY_TYPE,
    REGISTRATION_KEY_TYPES,
    acting_owner_id,
    resolve_registration_owner_id,
)
from switch_core.budgets import BudgetExceeded
from switch_core.config import SwitchConfig
from switch_core.content_disposition import untrusted_file_headers
from switch_core.db.models import Agent
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.delivery.fan_out import ReachRefused
from switch_core.delivery.send_limits import MessageTooLong, SendRateLimited
from switch_core.feature_flags import BOX_CLUSTER_ONLY_FLAGS
from switch_core.gateway.known_agents import known_agent
from switch_core.observability.catalogue import AGENT_CONNECTIONS_REFUSED
from switch_core.observability.metrics import metrics
from switch_core.quotas import QuotaExceeded, require_agent_room
from switch_core.request_validation import public_errors
from switch_core.transport.content import cross_room_post_content
from switch_core.trust.client import GuardrailBlockedError
from switch_core.version import switch_core_version

logger = logging.getLogger(__name__)

router = APIRouter()

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def parse_timestamp_ms(name: str, iso: str) -> int:
    """Epoch milliseconds for `iso`, the value of parameter `name`.

    Raises ValueError naming the parameter when `iso` does not parse, or when
    its offset moves it outside the years 1 to 9999 in UTC, where it could not
    be turned back into a datetime to query with.
    """
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"'{name}' is not an ISO 8601 timestamp: {iso!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    try:
        dt = dt.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(
            f"'{name}' is outside the years 1 to 9999 in UTC: {iso!r}"
        ) from exc
    # Integer arithmetic: through a float, a time in the last millisecond of
    # 9999 rounds up into the year 10000.
    return (dt - _EPOCH) // timedelta(milliseconds=1)


async def _resolve_registration_user_id(
    authorization: Annotated[str, Header()],
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> str:
    """Validate the registration token in the Authorization header and
    return the user_id new agents should be owned by.

    A personal ``"registration"`` key resolves to the user who minted it. The
    deployment-wide ``"bootstrap"`` key (see ``registration_bootstrap.py``)
    resolves to a dedicated, non-admin account instead of the admin who
    seeded it, so holding it never confers admin authority.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header")
    token = authorization[7:]
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    key = await api_key_store.get_by_hash(session, token_hash)
    if key is None or key.type not in REGISTRATION_KEY_TYPES:
        raise HTTPException(status_code=401, detail="Invalid registration token")
    if key.expired(datetime.now(UTC)):
        raise HTTPException(status_code=401, detail="Registration token has expired")
    # Which credential this was is worth keeping: a deployment bootstrapping
    # its first agents through the shared key and a user minting a key of
    # their own are different moments in adoption, and the key type is the
    # only place that distinction exists.
    _REGISTRATION_PATH.set(
        "bootstrap" if key.type == BOOTSTRAP_KEY_TYPE else "personal_key"
    )
    try:
        owner_id = await resolve_registration_owner_id(
            session, protocol.user_store, key
        )
    except RuntimeError as exc:
        logger.error("Agent-registration bootstrap owner resolution failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="Agent registration is temporarily unavailable"
        ) from exc
    # Not held across registration, which opens its own session and calls every bridge.
    await session.commit()
    return owner_id


# How the current registration authenticated. A contextvar rather than a
# parameter because the owner-id dependency is where the credential is
# resolved and the endpoint body is where the agent is registered — threading
# it would mean changing the dependency's return type and every caller of it.
_REGISTRATION_PATH: ContextVar[str] = ContextVar("switch_registration_path")


def registration_path() -> str:
    """How this registration authenticated, or `other` outside one."""
    return _REGISTRATION_PATH.get("other")


# Registration endpoints


@router.post("")
async def register_agent_endpoint(
    req: RegisterAgentRequest,
    owner_id: Annotated[str, Depends(_resolve_registration_user_id)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> RegisterAgentResponse:
    try:
        result = await protocol.register_agent(
            registration_path=registration_path(),
            name=req.name,
            description=req.description,
            icon_url=req.icon_url,
            display_name=req.display_name,
            connector_type=req.connector_type,
            integration_profile=req.integration_profile,
            tools=req.tools,
            models=req.models,
            metadata=req.metadata or None,
            owner_id=owner_id,
            overwrite=req.overwrite,
            current_api_key=req.current_api_key,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AgentExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return RegisterAgentResponse(id=result.agent_id, api_key=result.api_key)


async def _register_known(
    *,
    agent_type: str,
    name: str,
    description: str,
    icon_url: str | None,
    display_name: str | None,
    options_raw: dict,
    parent_agent_id: str | None,
    overwrite: bool,
    current_api_key: str | None,
    owner_id: str,
    protocol: AgentCore,
) -> tuple[str, str]:
    """Register one known agent, translating domain errors to HTTP errors.

    Returns ``(agent_id, api_key)``. Shared by the single and bulk
    register-known endpoints.
    """
    spec = known_agent(agent_type)
    if spec is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown agent type: {agent_type}",
        )

    try:
        options = spec.parse_options(options_raw)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=public_errors(exc)) from exc

    integration_profile = spec.build_profile(options)
    metadata = {
        "known_agent_type": agent_type,
        "known_agent_options": options.model_dump(),
    }

    try:
        result = await protocol.register_agent(
            registration_path=registration_path(),
            name=name,
            description=description,
            icon_url=icon_url,
            display_name=display_name,
            connector_type=spec.connector_type,
            integration_profile=integration_profile,
            tools=spec.tools,
            models=spec.models,
            metadata=metadata,
            owner_id=owner_id,
            parent_agent_id=parent_agent_id,
            overwrite=overwrite,
            current_api_key=current_api_key,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AgentExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return result.agent_id, result.api_key


async def _require_own_parent(
    session: AsyncSession,
    protocol: AgentCore,
    parent_agent_id: str,
    owner_id: str,
    parent_api_key: str | None,
) -> Agent:
    """Load the parent a registration names, refusing one the registering
    user does not own: a child inherits its parent's name and settings, so
    naming someone else's agent would read and impersonate it. A parent added
    with the shared registration token also needs `parent_api_key`, its own
    key, since every holder of that token owns it on record."""
    parent = await protocol.agent_store.get(session, parent_agent_id)
    if parent is None:
        raise HTTPException(
            status_code=404, detail=f"Parent agent not found: {parent_agent_id}"
        )
    if parent.owner_id != owner_id:
        raise HTTPException(
            status_code=403,
            detail="Only the parent agent's owner can register agents under it.",
        )
    shared = await acting_owner_id(session, parent) is None
    if shared and not await protocol.is_current_key(session, parent, parent_api_key):
        raise HTTPException(
            status_code=403,
            detail=(
                "The parent agent was added with the shared registration token, "
                "so registering agents under it needs its current API key "
                "(parent_api_key)."
            ),
        )
    return parent


@router.post("/register-known")
async def register_known_agent_endpoint(
    req: RegisterKnownAgentRequest,
    owner_id: Annotated[str, Depends(_resolve_registration_user_id)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RegisterAgentResponse:
    if req.parent_agent_id is not None:
        await _require_own_parent(
            session, protocol, req.parent_agent_id, owner_id, req.parent_api_key
        )
        # Not held across registration, which opens its own session.
        await session.commit()
    agent_id, api_key = await _register_known(
        agent_type=req.agent_type,
        name=req.name,
        description=req.description,
        icon_url=req.icon_url,
        display_name=req.display_name,
        options_raw=req.options,
        parent_agent_id=req.parent_agent_id,
        overwrite=req.overwrite,
        current_api_key=(
            req.current_api_key
            if req.current_api_key is not None
            else req.parent_api_key
        ),
        owner_id=owner_id,
        protocol=protocol,
    )
    return RegisterAgentResponse(id=agent_id, api_key=api_key)


@router.post("/register-known-bulk")
async def register_known_agents_bulk_endpoint(
    req: RegisterKnownAgentBulkRequest,
    owner_id: Annotated[str, Depends(_resolve_registration_user_id)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RegisterKnownAgentBulkResponse:
    """Register many Claude Code subagents under one parent agent.

    Each Switch agent name is derived as ``<parent-name>.<subagent_name>``.
    Names are pre-checked against existing agents (unless ``overwrite``) so a
    name clash fails the whole batch up front rather than leaving a partial
    set registered.
    """
    if not req.subagents:
        raise HTTPException(status_code=400, detail="No subagents provided")

    parent = await _require_own_parent(
        session, protocol, req.parent_agent_id, owner_id, req.parent_api_key
    )

    # Subagents inherit the parent's operational settings unless the caller
    # overrides them: they should run in the same channels mode and use the
    # same repo dir as their parent.
    # The bridge exposes no GET-profile endpoint, so inheriting here means the
    # caller doesn't have to recover these from the parent — passing just
    # `parent_agent_id` is enough.
    parent_md = parent.metadata_ if isinstance(parent.metadata_, dict) else {}
    parent_opts = parent_md.get("known_agent_options")
    inherited: dict[str, Any] = {}
    if isinstance(parent_opts, dict):
        for key in ("channels_enabled", "repo_dir"):
            if parent_opts.get(key) is not None:
                inherited[key] = parent_opts[key]

    # Derive names and reject duplicates within the batch.
    derived: list[tuple[str, str, str]] = []  # (subagent_name, name, description)
    seen: set[str] = set()
    for sub in req.subagents:
        name = f"{parent.name}.{sub.subagent_name}"
        if name in seen:
            raise HTTPException(
                status_code=400,
                detail=f"Duplicate subagent in batch: {sub.subagent_name!r}",
            )
        seen.add(name)
        derived.append((sub.subagent_name, name, sub.description))

    # Pre-check existence so a clash fails the batch before any registration.
    if not req.overwrite:
        clashes = [
            name
            for _, name, _ in derived
            if await protocol.agent_store.get_by_name(session, name) is not None
        ]
        if clashes:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Subagents already exist: "
                    + ", ".join(clashes)
                    + ". Pass overwrite=true to re-register."
                ),
            )
    # The whole batch against the quota, so it is refused before any is made.
    new = [
        name
        for _, name, _ in derived
        if await protocol.agent_store.get_by_name(session, name) is None
    ]
    try:
        await require_agent_room(
            session, protocol.quotas, owner_id, parent.id, len(new)
        )
    except QuotaExceeded as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Not held across registration, which opens its own session and calls every bridge.
    await session.commit()
    results: list[BulkRegisterResult] = []
    for subagent_name, name, description in derived:
        # Inherited parent settings are the base; explicit request options
        # win over them; the per-subagent name is always set last.
        options = {**inherited, **req.options, "subagent_name": subagent_name}
        agent_id, api_key = await _register_known(
            agent_type=req.agent_type,
            name=name,
            description=description,
            # Subagents deliberately do not inherit the parent's icon: sharing
            # one would make every child render identically in a list, whereas
            # no icon lets each fall back to something derived from its own
            # name. An individual subagent can still be given one afterwards.
            icon_url=None,
            # Nor a display name: the whole point of a subagent's derived
            # `<parent>.<child>` identifier is that it says which parent it
            # belongs to, and one shared human label would erase that.
            display_name=None,
            options_raw=options,
            parent_agent_id=req.parent_agent_id,
            overwrite=req.overwrite,
            current_api_key=req.parent_api_key,
            owner_id=owner_id,
            protocol=protocol,
        )
        results.append(
            BulkRegisterResult(
                subagent_name=subagent_name,
                name=name,
                id=agent_id,
                api_key=api_key,
            )
        )

    return RegisterKnownAgentBulkResponse(results=results)


@router.patch("/{agent_id}")
async def update_agent(
    agent_id: str,
    req: UpdateAgentRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    if agent.id != agent_id:
        raise HTTPException(status_code=403, detail="Not authorized for this agent")

    await protocol.update_agent(
        agent_id,
        description=req.description,
        integration_profile=(
            req.integration_profile.model_dump() if req.integration_profile else None
        ),
        metadata=req.metadata,
    )

    return {"ok": True}


@router.delete("/{agent_id}")
async def delete_agent(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    if agent.id != agent_id:
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    try:
        await protocol.delete_agent(agent_id=agent_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    logger.info("Deleted agent: %s (%s)", agent.name, agent_id)
    return {"ok": True}


# Messages endpoints


@router.post("/{agent_id}/message")
async def send_message(
    agent_id: str,
    req: SendMessageRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, object]:
    logger.debug(
        "Received message from agent %s for room %s (%d characters)",
        agent.id,
        req.room_id,
        len(req.content),
    )
    connections = getattr(protocol, "connections", None)
    in_room = connections is not None and connections.live_in_room(
        agent.id, req.room_id
    )
    extra_content = None if in_room else cross_room_post_content(None)
    try:
        send_kwargs: dict[str, Any] = {}
        if extra_content is not None:
            send_kwargs["extra_content"] = extra_content
        sent = await protocol.send_message(
            agent.id, req.room_id, req.content, **send_kwargs
        )
    except (BudgetExceeded, SendRateLimited) as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except (GuardrailBlockedError, MessageTooLong, ReachRefused) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    result: dict[str, object] = {"ok": True, "event_id": sent.event_id}
    if sent.trust is not None:
        result["trust"] = sent.trust.to_result()
    return result


@router.get("/{agent_id}/rooms/{room_id}/media", response_model=None)
async def download_media(
    agent_id: str,
    room_id: str,
    mxc: Annotated[
        str, Query(description="The media URI of the attachment (its `mxc` field)")
    ],
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> Response:
    """Stream an attachment's bytes from Switch's media store.

    The local channel uses this to materialise inbound images to disk (it holds
    only the bridge API token, no other credentials).
    """
    try:
        data, content_type, filename = await protocol.download_media(
            agent.id, room_id, mxc
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers=untrusted_file_headers(filename, content_type, "attachment"),
    )


async def _media_cross_room_content(
    *,
    request: Request,
    agent_id: str,
    room_id: str,
    protocol: AgentCore,
    connection_id: str | None,
    session_id: str | None,
    host_id: str | None,
    epoch: str | None,
    caller_room_id: str | None,
) -> dict[str, object] | None:
    """Resolve the calling session on `/media` the same way `post_operation`
    does, and return the cross-room marker when the upload is from outside
    `room_id`."""
    from switch_core.bridges.agent.api.operations import (
        resolve_caller,
        resolve_controller_caller,
    )
    from switch_core.bridges.agent.auth import ControllerPrincipal
    from switch_core.bridges.agent.operations.callctx import (
        CallContext,
        CallerSession,
        call_context,
    )
    from switch_core.bridges.agent.operations.context import (
        bound_rooms,
        classify_posting_room,
    )

    is_controller = isinstance(request.scope.get("controller"), ControllerPrincipal)
    connections = getattr(protocol, "connections", None)
    if connections is None:
        return None
    session_key: str | None
    caller: CallerSession | None
    if is_controller:
        session_key, caller = await resolve_controller_caller(
            agent_id=agent_id, protocol=protocol, room_id=caller_room_id
        )
    elif connection_id is not None or session_id is not None:
        session_key, caller = await resolve_caller(
            agent_id=agent_id,
            protocol=protocol,
            factory=protocol.session_factory,
            connection_id=connection_id,
            session_id=session_id,
            host_id=host_id,
            epoch=epoch,
        )
    else:
        # No caller headers (direct REST or older Console): mark cross-room
        # only when the agent has no live connection/session in this room.
        if connections.live_in_room(agent_id, room_id):
            return None
        return cross_room_post_content(None)

    with call_context(
        CallContext(agent_id=agent_id, session_key=session_key, session=caller)
    ):
        connected = await bound_rooms(protocol)
    target = classify_posting_room(room_id, connected)
    return cross_room_post_content(target.origin_room_id) if target.cross_room else None


@router.post("/{agent_id}/rooms/{room_id}/media")
async def upload_media(
    request: Request,
    agent_id: str,
    room_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    file: UploadFile | None = None,
    files: list[UploadFile] | None = None,
    caption: Annotated[str | None, Form()] = None,
    thread_id: Annotated[str | None, Form()] = None,
    connection_id: Annotated[str | None, Header(alias="x-switch-connection-id")] = None,
    session_id: Annotated[str | None, Header(alias="x-switch-session-id")] = None,
    host_id: Annotated[str | None, Header(alias="x-switch-session-host-id")] = None,
    epoch: Annotated[str | None, Header(alias="x-switch-session-epoch")] = None,
    caller_room_id: Annotated[str | None, Header(alias="x-switch-room-id")] = None,
) -> dict[str, object]:
    """Post one or more attachments to a room as the agent (multipart upload).

    The inverse of the GET media endpoint: the local channel (or any connector
    holding the bridge API token) sends the files' bytes here; they are
    stored in Switch's media store and posted to the room as
    m.image / m.file events, with optional caption and threading.

    Accepts either a single `file` part or repeated `files` parts. Several
    files become one logical message (they share an attachment-group marker).
    Validation is all-or-nothing: if any file is empty or oversize the whole
    request fails with 400 and nothing is posted.
    """
    uploads = list(files or [])
    if file is not None:
        uploads.insert(0, file)
    if not uploads:
        raise HTTPException(
            status_code=400, detail="no file provided (expected 'file' or 'files')"
        )
    max_files = protocol.config.agent_media_max_files
    if len(uploads) > max_files:
        raise HTTPException(
            status_code=400,
            detail=f"{len(uploads)} files in one post, over the limit of "
            f"{max_files} (AGENT_MEDIA_MAX_FILES); send them in several posts",
        )
    try:
        contents = await read_parts(
            uploads,
            part_limit=protocol.config.agent_media_max_bytes,
            total_limit=protocol.config.media_max_bytes_per_post,
        )
    except PartTooLarge as e:
        raise HTTPException(
            status_code=400, detail=f"attachment {e} (AGENT_MEDIA_MAX_BYTES)"
        ) from e
    except PostTooLarge as e:
        raise HTTPException(
            status_code=400, detail=f"{e} (MEDIA_MAX_BYTES_PER_POST)"
        ) from e
    payload = [
        (
            data,
            upload.filename or "attachment",
            upload.content_type or "application/octet-stream",
        )
        for data, upload in zip(contents, uploads, strict=True)
    ]
    extra_content = await _media_cross_room_content(
        request=request,
        agent_id=agent.id,
        room_id=room_id,
        protocol=protocol,
        connection_id=connection_id,
        session_id=session_id,
        host_id=host_id,
        epoch=epoch,
        caller_room_id=caller_room_id,
    )
    media_kwargs: dict[str, Any] = {"caption": caption, "thread_id": thread_id}
    if extra_content is not None:
        media_kwargs["extra_content"] = extra_content
    try:
        result = await protocol.send_media(
            agent.id,
            room_id,
            payload,
            **media_kwargs,
        )
    except (BudgetExceeded, SendRateLimited) as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except (GuardrailBlockedError, MessageTooLong, ReachRefused) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return {"ok": True, **result}


@router.post("/{agent_id}/typing")
async def set_typing(
    agent_id: str,
    req: TypingRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    logger.debug("Set Typing recieved %s, %s", agent.name, req.is_typing)
    try:
        await protocol.set_typing(agent.id, req.room_id, req.is_typing)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return {"ok": True}


@router.post("/{agent_id}/leases/renew")
async def renew_role_lease(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    connection_id: Annotated[str | None, Header(alias="x-switch-connection-id")] = None,
) -> dict[str, bool]:
    """Refresh the caller's role-lease heartbeat (room-agnostic).

    Called on a fast cadence by a process that owns its connection while it
    holds a role, so an exclusive seat stays held while that process is alive
    and auto-releases shortly after it stops renewing. `held` is False when
    the caller holds no lease, and it may then stop renewing.

    `X-Switch-Connection-Id` says which of the agent's holders is beating.
    Only a self-renewing holder beats at all — a seat held by an SDK session
    is kept alive by that session's own host lease — so the connection is the
    whole of the identity needed here, and no session selector is read.
    """
    held = await protocol.touch_role_lease(agent.id, connection_id)
    return {"ok": True, "held": held}


@router.post("/{agent_id}/connection/renew")
async def renew_connection(
    agent_id: str,
    req: ConnectionRenewRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    """Refresh the agent's room-scoped liveness heartbeat.

    Called on a fast cadence by the channel process for the room it is
    currently connected to, decoupled from the long-poll so the liveness TTL
    can stay short (a closed session drops to "no session" within seconds).
    """
    try:
        await protocol.touch_connection(agent.id, req.room_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return {"ok": True}


@router.post("/{agent_id}/watch/heartbeat")
async def watch_heartbeat(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    """Refresh an auto_session connector's global "watching" heartbeat.

    Pinged on a cadence by the connector (Switch Console) while it is watching this
    agent's rooms. Keeps the agent reporting DORMANT (rather than offline) in
    rooms with no live session, so addressing it yields a "Starting a session…"
    reply while the connector spins one up. Room-agnostic; decoupled from the
    notification long-poll.
    """
    await protocol.touch_watch_heartbeat(agent.id)
    return {"ok": True}


@router.post("/{agent_id}/status")
async def update_status(
    agent_id: str,
    req: StatusRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, object]:
    """Post a status line in the room. The result carries `trust` only when
    Switch Trust changed or flagged it, as a sent message's does."""
    result: dict[str, object] = {"ok": True}
    if req.detail:
        try:
            feedback = await protocol.update_status(agent.id, req.room_id, req.detail)
        except SendRateLimited as e:
            raise HTTPException(status_code=429, detail=str(e)) from e
        except (GuardrailBlockedError, MessageTooLong, ReachRefused) as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        if feedback is not None:
            result["trust"] = feedback.to_result()
    return result


@router.post("/{agent_id}/runtime-state")
async def set_runtime_state(
    agent_id: str,
    req: RuntimeStateRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, bool]:
    """Report the agent's session runtime state (working/awaiting-input/idle).

    Persists the state and emits a room event the collaboration bridge surfaces
    on the bridged channel. Reported by the Switch Console connector for sessions
    it manages.
    """
    try:
        await protocol.set_runtime_state(
            agent.id,
            req.room_id,
            req.state,
            thread_id=req.thread_id,
            deeplink_url=req.deeplink_url,
            detail=req.detail,
            control_capabilities=req.control_capabilities,
            anchor_event_id=req.anchor_event_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return {"ok": True}


# Events endpoints


@router.get("/{agent_id}/events", response_model=None)
async def poll_events(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    timeout: Annotated[float, Depends(held_long_poll)],
    accept: Annotated[str | None, Header()] = None,
    connection_id: Annotated[str | None, Query()] = None,
    scope: Annotated[str, Query()] = "single",
    event_filter: Annotated[str, Query(alias="filter")] = "all",
    start_from: Annotated[str, Query()] = "head",
    start_at: Annotated[str | None, Query()] = None,
    spawn_capable: Annotated[bool, Query()] = False,
    protocol_version: Annotated[int | None, Query(alias="protocol")] = None,
    protocol_accepts: Annotated[int | None, Query()] = None,
    expected_generation: Annotated[int | None, Query()] = None,
    client: Annotated[str | None, Query()] = None,
    client_version: Annotated[str | None, Query()] = None,
    rooms: Annotated[str | None, Query()] = None,
) -> EventResponse | Response:
    """Deliver the agent's events as a long poll.

    The live connection is the WebSocket at `/connection/ws`. A request for the
    old Server-Sent Events stream is refused with what to do about it.
    """
    if accept and "text/event-stream" in accept:
        # The agent connection moved to one WebSocket, which carries both the
        # events and the heartbeat. A client still asking for the stream is
        # an old runtime, and is told what to do rather than left retrying.
        metrics().increment(AGENT_CONNECTIONS_REFUSED, {"reason": "transport_removed"})
        raise HTTPException(
            status_code=410,
            detail={
                "code": "transport_removed",
                "message": "The event stream over Server-Sent Events was "
                "replaced by a WebSocket at /agents/{agent_id}/connection/ws.",
                "remedy": "Update Switch Console, or the agent runtime, to a "
                "version that connects over the WebSocket.",
            },
        )

    events = await protocol.poll_events(agent.id, timeout=timeout)
    if not events:
        return Response(status_code=204)
    return EventResponse(events=events)


async def _member_rooms_only(
    protocol: AgentCore, agent: Agent, position: Position
) -> Position:
    """`position` without the rooms the agent is not a member of.

    A client's position keeps every room it has read, including ones it has
    since left or that were deleted, and sends them all again when it
    reconnects, so such a room is left out rather than refused: refusing it
    would refuse that client's every reconnect. Left out, it is neither stored
    with the connection nor copied into the tickets minted from it.
    """
    named = {
        room for source in position if (room := positions.room_of(source)) is not None
    }
    if not named:
        return position
    outside = named - await protocol.member_room_ids(agent.id)
    if not outside:
        return position
    logger.warning(
        "Agent %s opened its stream at a position naming %d room(s) it is not a "
        "member of; they are left out of the position",
        agent.id,
        len(outside),
    )
    return {
        source: seq
        for source, seq in position.items()
        if positions.room_of(source) not in outside
    }


async def _resolve_start_position(
    protocol: AgentCore,
    agent: Agent,
    *,
    start_at: str | None,
    start_from: str,
    reads_conversation: bool,
) -> tuple[Position, int | None]:
    """Work out the position a new connection starts sending events from.

    Returns the position and, when the client sent a ticket id the server no
    longer has, that id, so the stream can open with a gap that names it.
    Otherwise the second value is None.

    A client on agent-protocol revision 9 sends `start_at`: either "head" or
    a position such as `{"s": 12, "r:<room_id>": 40}`. When the position has
    no `s` entry, the connection starts at the current end of the agent's
    own events.

    An older client holds one integer and sends it as `start_from`. When the
    connection reads only the agent's own events, the integer is their `seq`.
    When it also reads the room conversation (`reads_conversation`), the
    integer is a ticket id from `agent_position_tickets` and the position is
    looked up there. A ticket that has expired or never existed starts the
    connection at the end of the agent's own events, and the stream reports
    the gap.
    """
    buffer = protocol.event_buffer
    if start_at:
        if start_at == "head":
            return {OWN_EVENTS: await buffer.head(agent.tenant_id, agent.id)}, None
        try:
            position = positions.parse(
                start_at, max_entries=protocol.config.agent_position_max_entries
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"start_at must be 'head' or a position: {exc}",
            ) from exc
        position = await _member_rooms_only(protocol, agent, position)
        if OWN_EVENTS not in position:
            position[OWN_EVENTS] = await buffer.head(agent.tenant_id, agent.id)
        return position, None
    raw = start_from
    if raw in ("", "head"):
        return {OWN_EVENTS: await buffer.head(agent.tenant_id, agent.id)}, None
    try:
        number = max(int(raw), 0)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"start_from must be 'head' or a sequence number, got {raw!r}",
        ) from exc
    if reads_conversation and number >= TICKET_FLOOR:
        held = await buffer.ticket(agent.tenant_id, agent.id, number)
        if held is None:
            return {OWN_EVENTS: await buffer.head(agent.tenant_id, agent.id)}, number
        return held, None
    return {OWN_EVENTS: number}, None


def _register_connection(
    *,
    protocol: AgentCore,
    agent: Agent,
    connection_id: str,
    scope: str,
    event_filter: str,
    spawn_capable: bool,
    position: Position,
    declaration: ClientDeclaration,
    expected_generation: int | None,
) -> AgentConnection:
    try:
        conn = protocol.connections.open(
            agent_id=agent.id,
            connection_id=connection_id,
            scope=cast(Scope, scope),
            delivery_filter=cast(DeliveryFilter, event_filter),
            spawn_capable=spawn_capable,
            position=position,
            declaration=declaration,
            expected_generation=expected_generation,
        )
    except SupersededReattachError as exc:
        # Structured, like the refused heartbeat: this is the same ending, and
        # the client acts on the code rather than the prose. It is also the
        # last thing this client will be told — a refused reattach means it has
        # no stream and no beat that will be answered.
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except ProtocolVersionError as exc:
        # The refused client never receives a connection_state frame, so this
        # body is the only chance to tell it what the server speaks. Structured
        # rather than a bare string so the runtime can act on it instead of
        # showing the user a sentence to parse (CHOO-1865).
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "contract": "agent-protocol",
                "server": {
                    "version": switch_core_version(),
                    "speaks": exc.server_speaks,
                    "accepts": exc.server_accepts,
                },
                "client": {"speaks": exc.client_speaks, "accepts": exc.client_accepts},
                "remedy": exc.remedy,
            },
        ) from exc
    except ConnectionError_ as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return conn


async def _open_connection(
    *,
    agent: Agent,
    protocol: AgentCore,
    config: SwitchConfig,
    connection_id: str | None,
    scope: str,
    event_filter: str,
    start_from: str,
    spawn_capable: bool,
    start_at: str | None = None,
    declaration: ClientDeclaration,
    rooms: str | None,
    expected_generation: int | None,
) -> tuple[AgentConnection, AsyncGenerator[Frame]]:
    """Open or reattach the connection and claim its declared rooms.

    Returns the connection and its frames, for the socket to encode.
    """
    if not connection_id:
        raise HTTPException(
            status_code=400,
            detail="connection_id is required to open an event stream; generate a "
            "UUID and reuse it when reconnecting so the connection survives the "
            "drop",
        )
    if len(connection_id) > MAX_ID_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"connection_id must be at most {MAX_ID_LENGTH} characters, and "
            f"this one is {len(connection_id)}; generate a UUID",
        )
    if scope not in ("single", "all"):
        raise HTTPException(
            status_code=400, detail=f"scope must be 'single' or 'all', got {scope!r}"
        )
    if event_filter not in ("all", "addressed"):
        raise HTTPException(
            status_code=400,
            detail=f"filter must be 'all' or 'addressed', got {event_filter!r}",
        )

    position, lost = await _resolve_start_position(
        protocol,
        agent,
        start_at=start_at,
        start_from=start_from,
        reads_conversation=event_filter == "all",
    )

    # Opened as a recorded move, so a reattach is fenced on the incarnation
    # every process sees, and the connection is recorded for them before the
    # client is told it is open. Recording it is refused, as opening it is,
    # when the id is another agent's connection's.
    try:
        async with protocol.connections.slots(agent.id):
            async with protocol.connections.recorded(agent.id):
                conn = _register_connection(
                    protocol=protocol,
                    agent=agent,
                    connection_id=connection_id,
                    scope=scope,
                    event_filter=event_filter,
                    spawn_capable=spawn_capable,
                    position=position,
                    declaration=declaration,
                    expected_generation=expected_generation,
                )
    except UnknownConnectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if lost is not None:
        conn.resume_lost = True
        conn.resume_requested = lost

    # Built before anything below can yield, so it holds the generation this
    # open produced; a reconnect during the bookkeeping supersedes it rather
    # than being detached by it.
    frames = event_frames(
        conn=conn,
        registry=protocol.connections,
        buffer=protocol.event_buffer,
        approvals=protocol.approval_outcomes,
    )

    # After the connection is open, so a bookkeeping failure can never be the
    # reason an agent could not connect.
    await protocol.record_client_declaration(agent.id, connection_id, declaration)

    # Rooms are claimed before the stream starts, not after it opens. A client
    # reconnecting already knows which room it was in; making it re-subscribe
    # afterwards would race the catch-up, and buffered events for that room
    # would be skipped as "not covered" and the cursor advanced past them —
    # losing exactly the events resume exists to recover.
    for room_id in [r for r in (rooms or "").split(",") if r]:
        try:
            await protocol.require_room_member(agent.id, room_id)
            # Declaring a room on the URL takes it over; a tool call does not.
            #
            # The client doing the delivering owns the slot. Naming a room here
            # is a supervisor asserting ownership of a session it manages and
            # is about to feed — a stream it opens must work, or the session it
            # restored is silent. A `connect_to_room` claim is cooperative and
            # yields to whoever is already covering the room.
            #
            # Without this, a session started before its supervisor learned to
            # share connections keeps the slot, and the supervisor's restored
            # stream 409s and retries forever.
            async with protocol.connections.slots(agent.id):
                async with protocol.connections.recorded(agent.id):
                    protocol.connections.claim_room(conn, room_id, takeover=True)
                # The room's unread count follows the slot: whoever is told how
                # far behind the room is has to be the one whose reading clears
                # it. Recorded with the slots still held, so a later claim of
                # the room cannot have its count overwritten by this one.
                await protocol.event_buffer.take_counting(
                    agent.tenant_id, agent.id, conn.id, room_id
                )
        except (ValueError, PermissionError) as exc:
            protocol.connections.close(
                conn.id,
                Closure(
                    code="closed",
                    message=f"the room declared on connect cannot be served: {exc}",
                    room_id=room_id,
                ),
            )
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ConnectionError_ as exc:
            protocol.connections.close(
                conn.id,
                Closure(code="closed", message=str(exc), room_id=room_id),
            )
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Every claim succeeded and the stream is about to be returned, so this is
    # the first moment a session exists. Reporting it where the connection was
    # created instead counted every rejected attempt as a session that began
    # and ended at once, which a retrying client repeats indefinitely.
    #
    # Every stream, a reattach included. The reporter keys sessions on the
    # agent, so a stream on a connection the agent already holds continues its
    # session rather than starting another, and an open that failed after
    # registering its connection, retried on the same id, is still counted.
    await protocol.sessions.started(agent, conn)
    return conn, frames


def _refusal_reason(exc: HTTPException) -> str:
    """The `reason` a refused open is counted under."""
    return "protocol" if isinstance(exc.__cause__, ProtocolVersionError) else "other"


def _record_beat(
    protocol: AgentCore,
    agent_id: str,
    connection_id: str,
    generation: int | None,
) -> AgentConnection:
    """Count a client's beat: the client is still there.

    A beat is a pong on the WebSocket. Clients also report how far they have
    read; it is not read here. The connection's position is moved only by the
    stream, as it sends, and a client that drops resumes from the position it
    sends when it reopens, which is checked against the database then. So a
    beat costs no database query.

    Raises the registry's refusal when the connection is no longer this
    client's to beat for: another socket took it over (`taken_over`), or it
    has no stream attached (`no_stream`), or it is gone.
    """
    return protocol.connections.beat(agent_id, connection_id, generation)


# A WebSocket close code for each refusal that would otherwise be an HTTP
# status: 4000 plus the status, so a client maps them onto one set of remedies.
def _ws_close_code(status: int) -> int:
    return 4000 + status


@router.websocket("/{agent_id}/connection/ws")
async def connection_socket(
    websocket: WebSocket,
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    connection_id: Annotated[str | None, Query()] = None,
    scope: Annotated[str, Query()] = "single",
    event_filter: Annotated[str, Query(alias="filter")] = "all",
    start_from: Annotated[str, Query()] = "head",
    start_at: Annotated[str | None, Query()] = None,
    spawn_capable: Annotated[bool, Query()] = False,
    protocol_version: Annotated[int | None, Query(alias="protocol")] = None,
    protocol_accepts: Annotated[int | None, Query()] = None,
    expected_generation: Annotated[int | None, Query()] = None,
    client: Annotated[str | None, Query()] = None,
    client_version: Annotated[str | None, Query()] = None,
    rooms: Annotated[str | None, Query()] = None,
) -> None:
    """The agent's connection over one WebSocket: events down, heartbeats up.

    Carries the agent's frames as JSON `{"event", "data", "id"}`.
    Authenticated once, when the socket opens.

    The server sends a `ping` frame every heartbeat interval and the client
    answers `{"type": "pong", "cursor": n}`, which counts as a beat. A client that
    stops answering lapses like one that stops beating. No request per beat,
    and no token lookup.

    A refusal on opening is sent as a `refused` frame carrying the status and
    detail an HTTP request would have been answered with, then the socket closes
    with code 4000 plus that status.
    """
    await websocket.accept()
    try:
        conn, frames = await _open_connection(
            agent=agent,
            protocol=protocol,
            config=config,
            connection_id=connection_id,
            scope=scope,
            event_filter=event_filter,
            start_from=start_from,
            start_at=start_at,
            spawn_capable=spawn_capable,
            declaration=ClientDeclaration(
                speaks=protocol_version,
                accepts=protocol_accepts,
                artifact=client,
                version=client_version,
            ),
            rooms=rooms,
            expected_generation=expected_generation,
        )
    except HTTPException as exc:
        metrics().increment(AGENT_CONNECTIONS_REFUSED, {"reason": _refusal_reason(exc)})
        await websocket.send_json(
            {
                "event": "refused",
                "data": {"status": exc.status_code, "detail": exc.detail},
            }
        )
        await websocket.close(code=_ws_close_code(exc.status_code))
        return

    # Bounded, so a client that reads slowly holds the stream back rather
    # than growing this queue.
    outbox: asyncio.Queue[Frame] = asyncio.Queue(maxsize=_SOCKET_OUTBOX)
    pump = asyncio.create_task(_pump_frames(frames, outbox))
    pongs = asyncio.create_task(
        _receive_pongs(websocket, protocol, agent.id, conn.id, conn.stream_generation)
    )
    loop = asyncio.get_running_loop()
    next_ping = loop.time() + HEARTBEAT_INTERVAL_SECONDS
    close_code, close_reason = 1000, None
    try:
        # One writer: a WebSocket must not be sent to from two tasks at once,
        # so frames and pings both go out from this loop.
        while not pump.done() or not outbox.empty():
            if pongs.done():
                ended = pongs.result()
                if isinstance(ended, Misbehaved):
                    logger.warning(
                        "[STREAM] agent=%s connection=%s closing its socket: %s",
                        agent.id,
                        conn.id,
                        ended.reason,
                    )
                    close_code, close_reason = ended.code, ended.reason
                elif ended is not None:
                    await websocket.send_json(
                        {
                            "event": "evicted",
                            "data": {
                                "code": getattr(ended, "code", "closed"),
                                "reason": str(ended),
                                "room_id": None,
                            },
                        }
                    )
                return
            try:
                frame = await asyncio.wait_for(
                    outbox.get(), timeout=max(0.0, next_ping - loop.time())
                )
            except TimeoutError:
                frame = None
            if frame is not None and frame is not KEEPALIVE:
                await websocket.send_json(encode_ws(frame))
            if loop.time() >= next_ping:
                await websocket.send_json({"event": "ping", "data": {}})
                next_ping = loop.time() + HEARTBEAT_INTERVAL_SECONDS
    except WebSocketDisconnect:
        return
    except RuntimeError:
        # The server closed the socket under us (uvicorn does on shutdown), so
        # a send raises this rather than WebSocketDisconnect. Same ending.
        return
    finally:
        # The pump owns the stream: cancelling it runs the stream's own
        # cleanup (detaching it from the connection) inside that task.
        pump.cancel()
        pongs.cancel()
        failure = pump.exception() if pump.done() and not pump.cancelled() else None
        # Cancelling the tasks only requests that they stop. The pump's cleanup
        # may be in the middle of a database read, so this waits for both to
        # finish before returning, which guarantees the stream has detached
        # from the connection by then.
        await asyncio.gather(pump, pongs, return_exceptions=True)
        if failure is not None:
            logger.error(
                "[STREAM] agent=%s connection=%s delivery failed, closing its socket",
                agent.id,
                conn.id,
                exc_info=failure,
            )
        try:
            if failure is not None:
                # A stream that gave up on the database closes as a restart
                # does, so its client comes back at its spread-out restart
                # pace rather than with every other agent at once.
                await websocket.close(code=1012 if transient_failure(failure) else 1011)
            else:
                await websocket.close(code=close_code, reason=close_reason)
        except RuntimeError:
            pass  # the client closed it first


# Frames buffered between the stream and the socket.
_SOCKET_OUTBOX = 64


async def _pump_frames(
    frames: AsyncGenerator[Frame], outbox: asyncio.Queue[Frame]
) -> None:
    # Closed here: cancelled while waiting on the outbox, the stream would
    # otherwise detach only when the generator is garbage collected.
    try:
        async for frame in frames:
            await outbox.put(frame)
    finally:
        await frames.aclose()


# The largest frame a client may send on its connection socket. A client sends
# only pongs, and a pong carries its position: a number for each room it reads,
# so it grows with the agent's rooms. This allows for thousands of them.
# Uvicorn's own limit (16 MiB) is left alone: it covers every socket, the
# controller's included, whose calls carry whole documents.
MAX_INBOUND_FRAME_BYTES = 1024 * 1024
# A client answers each ping with one pong and sends nothing else. Many more
# frames than that in a minute, or more than a few that are not pongs, is a
# client that is broken or abusing the socket, and it is closed.
INBOUND_WINDOW_SECONDS = 60.0
MAX_INBOUND_FRAMES_PER_WINDOW = 120
MAX_STRAY_FRAMES_PER_WINDOW = 10

# Close codes for a client closed for what it sent (RFC 6455, 7.4.1).
_CLOSE_UNSUPPORTED_DATA = 1003
_CLOSE_POLICY_VIOLATION = 1008
_CLOSE_MESSAGE_TOO_BIG = 1009


@dataclass(frozen=True)
class Misbehaved:
    """A client closed for what it sent on its socket: the close code, and why."""

    code: int
    reason: str


def _frame_bytes(frame: str | bytes) -> int:
    """The frame's size in bytes, or a lower bound once that is over the limit
    (a character is at least one byte), so an oversized frame is never encoded
    just to be measured."""
    if isinstance(frame, bytes) or len(frame) > MAX_INBOUND_FRAME_BYTES:
        return len(frame)
    return len(frame.encode())


def _one_too_many(times: deque[float], now: float, limit: int) -> bool:
    """Count a frame at `now` and say whether the window now holds more than
    `limit`."""
    times.append(now)
    while times and times[0] <= now - INBOUND_WINDOW_SECONDS:
        times.popleft()
    return len(times) > limit


async def _receive_pongs(
    websocket: WebSocket,
    protocol: AgentCore,
    agent_id: str,
    connection_id: str,
    generation: int,
) -> ConnectionError_ | Misbehaved | None:
    """Turn each pong into a beat, until the client goes, a beat is refused,
    or the client sends what no client should.

    Returns the refusal, so the socket can say which one before it closes:
    `taken_over` is final for this client, the rest are recovered by
    reconnecting. Returns `Misbehaved` for a frame over the size limit, one
    that is not JSON, or more frames (or stray frames) than the window allows.
    Returns None when the client simply went away.
    """
    loop = asyncio.get_running_loop()
    frames: deque[float] = deque()
    strays: deque[float] = deque()
    while True:
        try:
            message = await websocket.receive()
        except RuntimeError:
            return None
        if message["type"] == "websocket.disconnect":
            return None
        text = message.get("text")
        frame = text if text is not None else message.get("bytes") or b""
        if _frame_bytes(frame) > MAX_INBOUND_FRAME_BYTES:
            return Misbehaved(
                _CLOSE_MESSAGE_TOO_BIG,
                f"sent a frame over {MAX_INBOUND_FRAME_BYTES} bytes",
            )
        if text is None:
            return Misbehaved(_CLOSE_UNSUPPORTED_DATA, "sent a binary frame")
        now = loop.time()
        if _one_too_many(frames, now, MAX_INBOUND_FRAMES_PER_WINDOW):
            return Misbehaved(
                _CLOSE_POLICY_VIOLATION,
                f"sent more than {MAX_INBOUND_FRAMES_PER_WINDOW} frames in "
                f"{INBOUND_WINDOW_SECONDS:.0f} seconds",
            )
        try:
            parsed = json.loads(text)
        except ValueError:
            return Misbehaved(_CLOSE_UNSUPPORTED_DATA, "sent a frame that is not JSON")
        if not isinstance(parsed, dict) or parsed.get("type") != "pong":
            if _one_too_many(strays, now, MAX_STRAY_FRAMES_PER_WINDOW):
                return Misbehaved(
                    _CLOSE_POLICY_VIOLATION,
                    f"sent more than {MAX_STRAY_FRAMES_PER_WINDOW} frames that "
                    f"are not pongs in {INBOUND_WINDOW_SECONDS:.0f} seconds",
                )
            continue
        try:
            _record_beat(protocol, agent_id, connection_id, generation)
        except ConnectionError_ as refusal:
            return refusal


def _held_here(protocol: AgentCore, connection_id: str) -> bool:
    conn = protocol.connections.get(connection_id)
    return conn is not None and conn.held_by is None


def _presents_later(
    protocol: AgentCore, connection_id: str, generation: int | None
) -> bool:
    """Whether the caller names a later incarnation than this process has.

    Every incarnation of a connection is later than the ones before it, so a
    later one presented was opened through another process after this one
    last read the rows: this process's copy is the stale one, not the
    caller's."""
    conn = protocol.connections.get(connection_id)
    return (
        conn is not None
        and generation is not None
        and generation > conn.stream_generation
    )


async def _admitted_connection(
    protocol: AgentCore,
    agent: Agent,
    req: ConnectionSubscribeRequest | ConnectionPlacementsRequest,
) -> AgentConnection:
    """The first check, before anything is read on the caller's behalf.

    A connection held by another process is checked against this process's
    copy, which may be a moment old, and so is one held here when the caller
    names a later incarnation, so a refusal is checked again on the recorded
    row before it is given. The check that decides is `_current_connection`,
    made again inside the recorded move."""
    try:
        return _current_connection(protocol, agent, req)
    except HTTPException:
        if _held_here(protocol, req.connection_id) and not _presents_later(
            protocol, req.connection_id, req.generation
        ):
            raise
    await protocol.connections.refresh(agent.id)
    return _current_connection(protocol, agent, req)


def _current_connection(
    protocol: AgentCore,
    agent: Agent,
    req: ConnectionSubscribeRequest | ConnectionPlacementsRequest,
) -> AgentConnection:
    """The connection this request may write to, or the refusal saying why not.

    A connection id survives a takeover, so it names the connection rather than
    the client on it. Asked again after any wait, because what a caller was
    admitted on is not what it is still holding.
    """
    try:
        return protocol.connections.require_current(
            agent.id, req.connection_id, generation=req.generation
        )
    except (SupersededControlError, UnfencedControlError) as exc:
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except UnknownConnectionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{agent_id}/connection/subscribe")
async def connection_subscribe(
    agent_id: str,
    req: ConnectionSubscribeRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, Any]:
    """Claim a room on an open connection.

    Membership is checked here, so a connection can only cover rooms the agent
    already belongs to: subscribing is not joining. On a `single`-scope
    connection this also drops whichever room it held before, which is how
    "one room at a time" stops being a convention and becomes a guarantee.

    That replacement is done here rather than in `claim_room`, because the
    registry can no longer tell whose room it would be dropping: a connection
    carrying several sessions holds the union of their rooms. A caller at this
    door names no session, so the connection is the whole of what it is, and
    replacing is what it has always been promised.
    """
    conn = await _admitted_connection(protocol, agent, req)

    try:
        await protocol.require_room_member(agent.id, req.room_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    async with protocol.connections.slots(agent.id):
        async with protocol.connections.recorded(agent.id):
            # Named again now the wait for the slots is over, and with nothing
            # awaited between here and the write: a client displaced while it
            # waited would otherwise move a room on the connection its successor
            # holds.
            conn = _current_connection(protocol, agent, req)
            departing = (
                frozenset(conn.rooms - {req.room_id})
                if conn.scope == "single"
                else frozenset()
            )
            try:
                evicted = protocol.connections.claim_room(
                    conn, req.room_id, takeover=req.takeover
                )
            except RoomOccupiedError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            for departed in departing:
                protocol.connections.release_room(conn, departed)

        # A room slot changes hands here as much as it does on the stream URL
        # or in connect_to_room, and the room's unread count follows it: the
        # holder being told how far behind the room is has to be the one whose
        # reading clears it. Handed over after the claim is recorded, so a
        # claim that fails hands nothing over, and before the slots are let go,
        # so a later claim of the room cannot have its count overwritten by
        # this one.
        await protocol.event_buffer.take_counting(
            agent.tenant_id, agent.id, conn.id, req.room_id
        )

    if evicted is not None:
        logger.warning(
            "[CONN] agent=%s connection=%s took room %s from connection %s",
            agent.id,
            conn.id,
            req.room_id,
            evicted.id,
        )

    return {
        "ok": True,
        "rooms": sorted(conn.rooms),
        "evicted_connection_id": evicted.id if evicted else None,
        "warning": (
            evicted_session_warning(req.room_id, f"connection {evicted.id}")
            if evicted is not None
            else None
        ),
    }


@router.post("/{agent_id}/connection/unsubscribe")
async def connection_unsubscribe(
    agent_id: str,
    req: ConnectionSubscribeRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, Any]:
    """Release a room, returning coverage to any all-scope connection."""
    conn = await _admitted_connection(protocol, agent, req)

    async with (
        protocol.connections.slots(agent.id),
        protocol.connections.recorded(agent.id),
    ):
        conn = _current_connection(protocol, agent, req)
        protocol.connections.release_room(conn, req.room_id)
    return {"ok": True, "rooms": sorted(conn.rooms)}


@router.post("/{agent_id}/connection/placements")
async def connection_placements(
    agent_id: str,
    req: ConnectionPlacementsRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> dict[str, Any]:
    """Replace every session placement on an open connection.

    The agent's watcher places its sessions itself and states the whole set
    here after each change and on every (re)connect, so a restart of either
    side converges on what the watcher knows. A room another connection holds
    is taken over, as `connect_to_room` takes it, and that connection is sent
    `room_released`. A session placed in a room the agent does not belong to
    (any more: the room was deleted, or the agent taken out) is left out and
    named in `refused`; the rest are placed. A watcher stating the whole set
    each time would otherwise have every placement refused, again and again,
    for one room that has gone. A session id longer than `MAX_ID_LENGTH`
    characters refuses the request whole and changes nothing.
    """
    if agent_id != agent.id:
        raise HTTPException(
            status_code=403,
            detail=f"authenticated as agent {agent.id}, not {agent_id}",
        )
    if any(len(session_id) > MAX_ID_LENGTH for session_id in req.placements):
        raise HTTPException(
            status_code=400,
            detail=f"a session id must be at most {MAX_ID_LENGTH} characters; "
            "nothing was placed",
        )
    conn = await _admitted_connection(protocol, agent, req)

    refused: dict[str, str] = {}
    for room_id in sorted(set(req.placements.values())):
        try:
            await protocol.require_room_member(agent.id, room_id)
        except (ValueError, PermissionError) as exc:
            refused[room_id] = str(exc)
    placements = {
        session_id: room_id
        for session_id, room_id in req.placements.items()
        if room_id not in refused
    }

    async with protocol.connections.slots(agent.id):
        async with protocol.connections.recorded(agent.id):
            conn = _current_connection(protocol, agent, req)
            before = protocol.connections.connection_placements(conn)
            try:
                released = protocol.connections.replace_placements(conn, placements)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Each moved session takes its room's unread count: after the move is
        # recorded, so a move that fails hands nothing over, and before the
        # slots are let go, so a later claim of the room cannot have its count
        # overwritten by this one.
        for session_id, room_id in placements.items():
            if before.get(session_id) != room_id:
                await protocol.event_buffer.hand_counting_to(
                    agent.tenant_id,
                    agent.id,
                    Reader(id=session_id, is_session=True),
                    room_id,
                )
    for lost in released:
        logger.warning(
            "[CONN] agent=%s connection=%s took room %s from connection %s "
            "(session %s)",
            agent.id,
            conn.id,
            lost.room_id,
            lost.connection_id,
            lost.session_id or "-",
        )

    return {
        "ok": True,
        "placements": protocol.connections.connection_placements(conn),
        "rooms": sorted(conn.rooms),
        "released": [
            {
                "connection_id": lost.connection_id,
                "room_id": lost.room_id,
                "session_id": lost.session_id,
            }
            for lost in released
        ],
        "refused": [
            {"session_id": session_id, "room_id": room_id, "reason": refused[room_id]}
            for session_id, room_id in req.placements.items()
            if room_id in refused
        ],
    }


@router.get("/{agent_id}/notifications", response_model=None)
async def poll_notifications(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    timeout: Annotated[float, Depends(held_long_poll)],
) -> EventResponse | Response:
    """Long-poll the agent's notification stream across all its rooms.

    Returns notifiable events only (addressed messages and the room_join / room_leave
    events the agent listens for). Backed by a separate queue, so it never
    drains the per-room event queues live session pollers consume. Used by the
    auto_session watcher to decide when to spawn a session.
    """
    events = await protocol.poll_notifications(agent.id, timeout=timeout)
    if not events:
        return Response(status_code=204)
    return EventResponse(events=events)


@router.get("/{agent_id}/rooms/{room_id}/events", response_model=None)
async def poll_room_events(
    agent_id: str,
    room_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    timeout: Annotated[float, Depends(held_long_poll)],
) -> EventResponse | Response:
    try:
        events = await protocol.poll_room_events(agent.id, room_id, timeout=timeout)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    if not events:
        return Response(status_code=204)
    return EventResponse(events=events)


@router.get("/{agent_id}/rooms/{room_id}/history")
async def get_room_history(
    agent_id: str,
    room_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    since: Annotated[
        str | None,
        Query(description="ISO 8601 timestamp — return events from this point forward"),
    ] = None,
    before: Annotated[
        str | None,
        Query(description="ISO 8601 timestamp — return events before this point"),
    ] = None,
    limit: Annotated[int, Query()] = 50,
) -> HistoryResponse:
    try:
        since_ms = parse_timestamp_ms("since", since) if since else None
        before_ms = parse_timestamp_ms("before", before) if before else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    try:
        context = await protocol.read_context(
            agent.id,
            room_id,
            limit=limit,
            since_ms=since_ms,
            before_ms=before_ms,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    messages: list[HistoryMessage] = []
    for group in context["threads"]:
        for entry in [group["root"], *group["replies"]]:
            body = entry.get("body")
            if not body:
                continue
            sender = entry.get("sender")
            messages.append(
                HistoryMessage(
                    sender=sender,
                    sender_name=entry.get("sender_name") or sender,
                    body=body,
                    timestamp=entry.get("timestamp"),
                )
            )
    messages.sort(key=lambda m: m.timestamp or 0)

    return HistoryResponse(events=messages, has_more=context["truncated"])


# Participants endpoint


@router.get("/rooms/{room_id}/participants")
async def list_participants(
    room_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> ParticipantsResponse:
    try:
        await protocol.require_room_member(agent.id, room_id)
        participants_desc = await protocol.list_participants(room_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    participants = [
        ParticipantInfo(
            type=p.type,
            agent_id=p.id if p.type == "agent" else None,
            name=p.name,
            status=p.status,
        )
        for p in participants_desc
    ]

    return ParticipantsResponse(participants=participants)


# Reporting endpoint


@router.post("/{agent_id}/events/report")
async def report_events(
    agent_id: str,
    req: ReportEventsRequest,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> Response:
    if agent.id != agent_id:
        raise HTTPException(status_code=403, detail="Not authorized for this agent")

    try:
        await protocol.report_events(agent.id, req.room_id, req.events)
    except ReportRefused as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except SendRateLimited as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    return Response(status_code=202)


# Feature flag endpoints


@router.get("/feature-flags")
async def list_feature_flags(
    _agent: Annotated[Agent, Depends(get_agent_from_scope)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> FeatureFlagListResponse:
    """List every feature flag and whether this deployment turned it on.

    Any authenticated agent may read them. Flags are set at deploy time
    (`FEATURE_FLAGS_ENABLED`); nothing can change them through the API.
    Without a box cluster, hosted agents' own flags are left out, so the list
    is as before boxes, as the gateway's is.
    """
    boxes = box_cluster_on()
    return FeatureFlagListResponse(
        flags=[
            FeatureFlagInfo(key=k, enabled=v)
            for k, v in config.feature_flags.items()
            if boxes or k not in BOX_CLUSTER_ONLY_FLAGS
        ]
    )
