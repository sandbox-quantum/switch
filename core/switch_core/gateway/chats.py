"""`/chats`: Switch Console's view of the rooms a person is a member of.

Every route except creating a chat requires the caller's membership of the
room (`ChatService.require_member`); adding a member or adding or removing
an agent requires managing it.
Owning an agent in a chat one started keeps one a
member of it (`sync_owned_rooms`), so the list, the event stream and the room
routes bring that up to date first.
Refusals are `ChatError`s, answered as `{"detail": {"code", "message"}}`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import datetime
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.body_limit import PartTooLarge, read_part
from switch_core.bridges.agent.commands import COMMANDS_BY_NAME, commands_for
from switch_core.chats import require_room_kind
from switch_core.chats.service import (
    ChatError,
    ChatService,
    RemovalReason,
    RoomControl,
)
from switch_core.chats.stream_reads import Page
from switch_core.chats.views import (
    CamelModel,
    ChatMember,
    ChatMention,
    ChatMessage,
    ChatSummary,
    chat_messages,
    chat_summaries,
)
from switch_core.config import SwitchConfig
from switch_core.content_disposition import untrusted_file_headers
from switch_core.db.models import (
    AgentSessionActivityItem,
    Message,
    Room,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.plugin_store import RoomItemStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.agent_sessions import ApprovalRequestView
from switch_core.gateway.auth import (
    get_current_user,
    session_id_of,
    session_identity,
    session_still_enters,
)
from switch_core.gateway.dependencies import get_config, get_user_store
from switch_core.gateway.paging import (
    LIST_PAGE_MAX,
    Cursor,
    Limit,
    decode_cursor,
    next_cursor,
    say_next,
)
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.service import Plugins, kind_refusal
from switch_core.plugins.views import RoomItemView
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.session_activity.listener import Change, RoomSubscription
from switch_core.session_activity.visibility import (
    WORKING_TITLE,
    ActivityViewer,
    ShownRow,
    shown_by_its_turn,
    shown_rows,
)
from switch_core.shielded import finish_shielded

logger = logging.getLogger(__name__)

router = APIRouter()

PING_SECONDS = 20.0
ACTIVITY_QUEUE_MAX = 256
# How often a stream checks that the session it was opened with still
# stands, which is how a sign-out ends it.
RECHECK_SECONDS = 30.0
# How often a stream re-reads every room of the caller's on its own. Changes to
# their rooms wake it through signals and its own rooms' notifications, so
# this only recovers one of those that was missed.
REREAD_SECONDS = 120.0
# The least time between two passes of one chat stream woken by its rooms. A
# room's first message after a quiet spell is sent at once; the rows that
# follow it within this are sent together, in one pass, rather than one pass
# each: an agent that posts as it works rings its rooms many times a second.
COALESCE_SECONDS = 0.2
_CATCH_UP_PAGE = 200
# Revisions one activity stream remembers before forgetting them all.
_ACTIVITY_SENT_MAX = 10_000
# Activity stream wake-ups that are not a change: reload everything, or
# re-read the caller's rooms.
_RESYNC = object()
_MEMBERSHIPS = object()
MAX_PAGE = 200
_ROOM_ITEMS = RoomItemStore()


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service  # type: ignore[no-any-return]


async def chat_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ChatError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


class ChatList(CamelModel):
    chats: list[ChatSummary]
    # Where the next page starts, when this one stopped short of the end
    # (`gateway/paging.py`). Never set for the archived list.
    next_cursor: str | None = None


class ChatEnvelope(CamelModel):
    chat: ChatSummary


class CreateChatRequest(CamelModel):
    """`agentIds` names the chat's agents, none or more; `agentId` is the
    one-agent form earlier clients send. Exactly one of the two is given.
    `memberUserIds` are the other people to add."""

    agent_id: str | None = None
    agent_ids: list[str] | None = None
    member_user_ids: list[str] = []
    name: str | None = None
    request_id: str
    # What the agent says as it joins, instead of its usual line; older
    # clients send none.
    greeting: str | None = None
    # "group" makes a group even of one agent and nobody else, which would
    # otherwise be a direct chat; older clients send none.
    kind: Literal["group"] | None = None
    # Makes the direct chat a private channel on this collaboration bridge
    # (Slack), with the caller's own linked account; older clients send none.
    bridge_id: str | None = None
    # Only finishes the create this request id already started: 404 when it
    # started none; older clients send none.
    resume_only: bool = False
    # The caller's direct chat with the agent where it posts a link to the
    # bridged chat once made (switch-buddy's Welcome chat); older clients
    # send none.
    announce_room_id: str | None = None
    # The room's own settings, as a room made on a messaging app takes them;
    # older clients send none. The visibilities go together.
    description: str | None = None
    instructions: str | None = None
    group_id: str | None = None
    read_visibility: str | None = None
    write_visibility: str | None = None
    # Refused: a room of a kind is made only by an action of the plug-in that
    # owns the kind (`POST /plugins/{slug}/actions/{name}`), and the refusal
    # names it. Older clients made rooms of a kind with it.
    room_kind: str | None = None
    # False starts the room in Mentions only (`!follow-ups off`), so only a
    # message that names an agent reaches it; older clients send none.
    follow_ups: bool | None = None

    def chosen_agents(self) -> list[str]:
        if (self.agent_id is None) == (self.agent_ids is None):
            raise ChatError(
                422,
                "AGENTS_REQUIRED",
                "Name the chat's agents in agentIds, or one in agentId; not both.",
            )
        ids = [self.agent_id] if self.agent_id is not None else self.agent_ids or []
        return list(dict.fromkeys(ids))


class MessagePage(CamelModel):
    messages: list[ChatMessage]
    head_seq: int
    has_more: bool


class SendRequest(CamelModel):
    request_id: str
    body: str
    thread_root_id: str | None = None
    upload_ids: list[str] = []
    mention_agent_id: str | None = None
    mention_agent_ids: list[str] = []
    mention_user_ids: list[str] = []
    mention_spans: list[ChatMention] = []


class CardPressRequest(CamelModel):
    request_id: str
    # The pressed Button's `id`, as the card names it.
    button_id: str


class ControlRequest(CamelModel):
    request_id: str
    agent_id: str
    command: RoomControl
    # The message whose turn a `retry` runs again; absent for every other control.
    message_id: str | None = None


class ControlAccepted(CamelModel):
    """The command is posted, not done: the agent answers it in the room,
    in a thread rooted at `commandId`."""

    command_id: str


class SentMessages(CamelModel):
    messages: list[ChatMessage]


class StagedUploadResponse(CamelModel):
    upload_id: str
    uri: str
    filename: str
    mimetype: str
    size: int


class MemberList(CamelModel):
    members: list[ChatMember]


class ChatCommand(CamelModel):
    name: str
    description: str
    # How it is typed, with its arguments: `!reset <target>`.
    usage: str


class ChatCommands(CamelModel):
    commands: list[ChatCommand]


class AddMemberRequest(CamelModel):
    user_id: str


class AddAgentRequest(CamelModel):
    agent_id: str


class ActivityItemView(CamelModel):
    """One step of a turn; `revision` only grows, so a lower one is stale."""

    agent_id: str
    session_id: str
    turn_id: str
    item_id: str
    kind: str
    subagent: bool = False
    revision: int
    status: str
    title: str
    text: str
    command_id: str | None
    room_id: str | None
    thread_id: str | None
    message_id: str | None
    # On a user message sent while another turn ran: "steered" or "queued".
    delivery: str | None
    # On a Switch tool call: the room_id passed by the agent (empty string: a
    # failed cross-room call to a room the agent isn't in).
    target_room_id: str | None = None
    # This viewer may see only that the step happened (`shown_rows`: the
    # room is set to "status", or the call reached a room they are not in):
    # title and text are blank, a tool call is titled "Working…" and names
    # no other room.
    blanked: bool = False
    occurred_at: datetime
    created_at: datetime
    updated_at: datetime

    @classmethod
    def shown(cls, shown: ShownRow[AgentSessionActivityItem]) -> ActivityItemView:
        """The row as `shown_rows` lets its viewer see it."""
        view = cls.of(shown.row)
        if not shown.blanked:
            return view
        return view.model_copy(
            update={
                "title": WORKING_TITLE if view.kind == "tool-activity" else "",
                "text": "",
                "subagent": False,
                "target_room_id": None,
                "blanked": True,
            }
        )

    @classmethod
    def of(cls, row: AgentSessionActivityItem) -> ActivityItemView:
        return cls(
            agent_id=row.agent_id,
            session_id=row.session_id,
            turn_id=row.turn_id,
            item_id=row.item_id,
            subagent=bool(row.subagent),
            kind=row.kind,
            revision=row.revision,
            status=row.status,
            title=row.title,
            text=row.text,
            command_id=row.command_id,
            room_id=row.room_id,
            thread_id=row.thread_id,
            message_id=row.message_id,
            delivery=row.delivery,
            target_room_id=row.target_room_id,
            occurred_at=row.occurred_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class RoomActivity(CamelModel):
    items: list[ActivityItemView]
    approvals: list[ApprovalRequestView]


def activity_views(
    rows: list[AgentSessionActivityItem], viewer: ActivityViewer
) -> list[ActivityItemView]:
    """What `viewer` receives of `rows`, the same for the room's activity
    snapshot and its live stream (`shown_rows`)."""
    return [ActivityItemView.shown(shown) for shown in shown_rows(rows, viewer)]


Service = Annotated[ChatService, Depends(get_chat_service)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def room_kind_query(
    room_kind: Annotated[str | None, Query(alias="roomKind")] = None,
) -> str | None:
    """The kind of room a listing is for: only rooms of that kind, or, when
    not given, only rooms of none."""
    if room_kind is None:
        return None
    try:
        return require_room_kind(room_kind)
    except ValueError as exc:
        raise ChatError(422, "BAD_ROOM_KIND", str(exc)) from exc


RoomKind = Annotated[str | None, Depends(room_kind_query)]


async def _summary(
    service: ChatService, session: AsyncSession, tenant_id: str, user: User, room: Room
) -> ChatSummary:
    [summary] = await _summaries(service, session, tenant_id, user, [room])
    return summary


async def _summaries(
    service: ChatService,
    session: AsyncSession,
    tenant_id: str,
    user: User,
    rooms: list[Room],
) -> list[ChatSummary]:
    """The rooms' summaries, read in a fixed number of queries."""
    if not rooms:
        return []
    return await chat_summaries(
        session,
        rooms,
        viewer_id=user.id,
        can_manage={room.id: service.can_manage(user, room) for room in rooms},
    )


async def _member_list(
    service: ChatService, session: AsyncSession, room: Room
) -> MemberList:
    return MemberList(
        members=[
            ChatMember(user_id=member.id, name=member.name, is_owner=is_owner)
            for member, is_owner in await service.members(session, room)
        ]
    )


@router.get("", response_model=ChatList)
async def list_chats(
    user: CurrentUser,
    service: Service,
    response: Response,
    room_kind: RoomKind,
    limit: Limit = LIST_PAGE_MAX,
    cursor: Cursor = None,
) -> ChatList:
    """The caller's chats of `roomKind` (or of none), oldest first, a page at
    a time, less the ones they hid with nothing said since: a page may hold
    fewer than `limit`."""
    tenant_id = require_tenant_id()
    await service.sync_owned_rooms(tenant_id, user.id)
    async with tenant_session(service.session_factory, tenant_id) as session:
        if not await service.has_tenant_role(session, tenant_id, user.id):
            return ChatList(chats=[])
        page, next_page = next_cursor(
            await service.page_chats(
                session,
                user.id,
                room_kind=room_kind,
                after=decode_cursor(cursor, by_time=True) if cursor else None,
                limit=limit,
            ),
            limit,
            lambda room: (room.created_at, room.id),
            what="chats",
            cursor=cursor,
        )
        say_next(response, next_page)
        hidden = await service.hidden_with_nothing_since(
            session, user.id, [room.id for room in page]
        )
        rooms = [room for room in page if room.id not in hidden]
        return ChatList(
            chats=await _summaries(service, session, tenant_id, user, rooms),
            next_cursor=next_page,
        )


@router.get("/archived", response_model=ChatList)
async def list_archived_chats(
    user: CurrentUser, service: Service, room_kind: RoomKind
) -> ChatList:
    """The caller's archived chats: those `GET /chats` would list were they
    not archived, hidden ones included."""
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        if not await service.has_tenant_role(session, tenant_id, user.id):
            return ChatList(chats=[])
        rooms = await service.archived_chats(session, user.id, room_kind)
        return ChatList(
            chats=await _summaries(service, session, tenant_id, user, rooms)
        )


@router.post("", response_model=ChatEnvelope)
async def create_chat(
    req: CreateChatRequest, user: CurrentUser, service: Service, request: Request
) -> ChatEnvelope:
    tenant_id = require_tenant_id()
    if req.room_kind is not None:
        kind = room_kind_query(req.room_kind)
        assert kind is not None
        plugins: Plugins = request.app.state.plugins
        async with tenant_session(service.session_factory, tenant_id) as session:
            raise kind_refusal(kind, await plugins.owner_of_kind(session, kind))
    room = await service.create_chat(
        tenant_id,
        user,
        agent_ids=req.chosen_agents(),
        member_user_ids=req.member_user_ids,
        name=req.name,
        request_id=req.request_id,
        greeting=req.greeting,
        kind=req.kind,
        bridge_id=req.bridge_id,
        resume_only=req.resume_only,
        announce_room_id=req.announce_room_id,
        description=req.description,
        instructions=req.instructions,
        group_id=req.group_id,
        read_visibility=req.read_visibility,
        write_visibility=req.write_visibility,
        follow_ups=req.follow_ups,
    )
    async with tenant_session(service.session_factory, tenant_id) as session:
        return ChatEnvelope(
            chat=await _summary(service, session, tenant_id, user, room)
        )


def _session_check(
    service: ChatService,
    user_store: UserStore,
    user: User,
    request: Request,
    tenant_id: str,
) -> Callable[[], Coroutine[Any, Any, bool]]:
    """What a stream asks at each re-read: whether the session it was opened
    with still stands, and may still enter its workspace, or the account's
    sessions have been ended, this one signed out of, its identity-provider
    session ended, or the workspace left or archived since."""
    session_version = user.session_version
    session_id = session_id_of(request)
    identity_session = session_identity(request)

    async def still_current() -> bool:
        return await session_still_enters(
            request,
            service.session_factory,
            user_store,
            user.id,
            session_version,
            session_id,
            identity_session,
            tenant_id,
        )

    return still_current


@router.get("/events")
async def chat_events_stream(
    request: Request,
    user: CurrentUser,
    service: Service,
    user_store: Annotated[UserStore, Depends(get_user_store)],
    room_kind: RoomKind,
    after: Annotated[str | None, Query()] = None,
) -> StreamingResponse:
    tenant_id = require_tenant_id()
    return StreamingResponse(
        chat_events(
            service,
            tenant_id,
            user,
            parse_after(after),
            room_kind=room_kind,
            ping_seconds=PING_SECONDS,
            recheck_seconds=RECHECK_SECONDS,
            reread_seconds=REREAD_SECONDS,
            session_current=_session_check(
                service, user_store, user, request, tenant_id
            ),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


class AgentCandidates(CamelModel):
    agent_ids: list[str]


@router.get("/agent-candidates", response_model=AgentCandidates)
async def agent_candidates(
    user: CurrentUser,
    service: Service,
    room_id: Annotated[str | None, Query(alias="roomId")] = None,
    group_id: Annotated[str | None, Query(alias="groupId")] = None,
) -> AgentCandidates:
    """The agents the caller could add to a new chat, filed in `groupId` if
    given, or with `roomId` to that chat, which they must manage."""
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        return AgentCandidates(
            agent_ids=await service.agent_candidates(
                session, tenant_id, user, room_id, new_group_id=group_id
            )
        )


@router.get("/activity/events")
async def chat_activity_stream(
    request: Request,
    user: CurrentUser,
    service: Service,
    user_store: Annotated[UserStore, Depends(get_user_store)],
    room_kind: RoomKind,
) -> StreamingResponse:
    tenant_id = require_tenant_id()
    return StreamingResponse(
        chat_activity_events(
            service,
            tenant_id,
            user,
            room_kind=room_kind,
            ping_seconds=PING_SECONDS,
            recheck_seconds=RECHECK_SECONDS,
            reread_seconds=REREAD_SECONDS,
            queue_max=ACTIVITY_QUEUE_MAX,
            session_current=_session_check(
                service, user_store, user, request, tenant_id
            ),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/{room_id}/activity", response_model=RoomActivity)
async def room_activity(
    room_id: str, user: CurrentUser, service: Service
) -> RoomActivity:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        items, approvals = await service.room_activity(session, room.id)
        viewer = await service.activity_viewer(session, user, room, items)
        return RoomActivity(
            items=activity_views(items, viewer),
            approvals=[ApprovalRequestView.of(row) for row in approvals],
        )


@router.get("/{room_id}/messages", response_model=MessagePage)
async def list_messages(
    room_id: str,
    user: CurrentUser,
    service: Service,
    before_seq: Annotated[int | None, Query(alias="beforeSeq")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> MessagePage:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        rows, head_seq, has_more = await service.page(
            session, room.id, before_seq, limit
        )
        return MessagePage(
            messages=await chat_messages(session, room, rows),
            head_seq=head_seq,
            has_more=has_more,
        )


@router.get("/{room_id}/threads/{root_id}/messages", response_model=MessagePage)
async def list_thread_messages(
    room_id: str,
    root_id: str,
    user: CurrentUser,
    service: Service,
    before_seq: Annotated[int | None, Query(alias="beforeSeq")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> MessagePage:
    """The thread's replies, paged like `/messages`; the root is not one."""
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        rows, head_seq, has_more = await service.thread_page(
            session, room, root_id, before_seq, limit
        )
        return MessagePage(
            messages=await chat_messages(session, room, rows),
            head_seq=head_seq,
            has_more=has_more,
        )


@router.post("/{room_id}/attachments", response_model=StagedUploadResponse)
async def upload_attachment(
    room_id: str,
    user: CurrentUser,
    service: Service,
    file: Annotated[UploadFile, File()],
    upload_id: Annotated[str, Form(alias="uploadId")],
) -> StagedUploadResponse:
    tenant_id = require_tenant_id()
    try:
        data = await read_part(file, service.media_max_bytes)
    except PartTooLarge as e:
        raise ChatError(422, "ATTACHMENT_REFUSED", f"{e}.") from e
    staged = await service.stage_upload(
        tenant_id,
        user,
        room_id,
        upload_id=upload_id,
        data=data,
        filename=file.filename or "attachment",
        mimetype=file.content_type or "application/octet-stream",
    )
    log_security_event(
        SecuritySignal.ATTACHMENT_UPLOADED,
        tenant_id=tenant_id,
        actor_user_id=user.id,
        target_type="room",
        target_id=room_id,
        agent_id=None,
        room_id=room_id,
        details={"media_uri": staged.uri, "size": staged.size},
    )
    return StagedUploadResponse(
        upload_id=staged.upload_id,
        uri=staged.uri,
        filename=staged.filename,
        mimetype=staged.mimetype,
        size=staged.size,
    )


def room_command(body: str) -> tuple[str, str] | None:
    """`(name, args)` when `body` is a room command a member can type here
    (`!name args`, split as the platform bridges split one), else None. Only a
    command Switch has is taken: "!important" stays a message."""
    text = body.strip()
    if not text.startswith("!"):
        return None
    parts = text.split(None, 1)
    name = parts[0][1:]
    if name not in COMMANDS_BY_NAME:
        return None
    return name, parts[1].strip() if len(parts) > 1 else ""


@router.post("/{room_id}/messages", response_model=SentMessages)
async def send_message(
    room_id: str, req: SendRequest, user: CurrentUser, service: Service
) -> SentMessages:
    tenant_id = require_tenant_id()
    room, posted = await service.send(
        tenant_id,
        user,
        room_id,
        request_id=req.request_id,
        body=req.body,
        thread_root_id=req.thread_root_id,
        upload_ids=req.upload_ids,
        mention_agent_id=req.mention_agent_id,
        mention_agent_ids=req.mention_agent_ids,
        mention_user_ids=req.mention_user_ids,
        mention_spans=req.mention_spans,
        command=None if req.upload_ids else room_command(req.body),
        card_press=None,
    )
    async with tenant_session(service.session_factory, tenant_id) as session:
        return SentMessages(messages=await chat_messages(session, room, posted))


@router.post("/{room_id}/cards/{card_id}/press", response_model=SentMessages)
async def press_card(
    room_id: str,
    card_id: str,
    req: CardPressRequest,
    user: CurrentUser,
    service: Service,
) -> SentMessages:
    """Press a Button on an agent's card (`card_id`, its message) as the
    signed-in member: posted as their message to the agent in the card's
    thread, the way a press on a messaging app is (`ChatService.press_card`).
    The answer is the posted message; a card takes one press."""
    tenant_id = require_tenant_id()
    room, posted = await service.press_card(
        tenant_id,
        user,
        room_id,
        request_id=req.request_id,
        card_id=card_id,
        button_id=req.button_id,
    )
    async with tenant_session(service.session_factory, tenant_id) as session:
        return SentMessages(messages=await chat_messages(session, room, posted))


@router.post("/{room_id}/controls", response_model=ControlAccepted, status_code=202)
async def send_control(
    room_id: str, req: ControlRequest, user: CurrentUser, service: Service
) -> ControlAccepted:
    command_id = await service.control(
        require_tenant_id(),
        user,
        room_id,
        request_id=req.request_id,
        agent_id=req.agent_id,
        command=req.command,
        message_id=req.message_id,
    )
    return ControlAccepted(command_id=command_id)


class WarmRequest(CamelModel):
    agent_id: str


@router.post("/{room_id}/warm", status_code=202)
async def warm_agent(
    room_id: str, req: WarmRequest, user: CurrentUser, service: Service
) -> Response:
    await service.warm(require_tenant_id(), user, room_id, agent_id=req.agent_id)
    return Response(status_code=202)


@router.get("/{room_id}/media")
async def get_media(
    room_id: str,
    user: CurrentUser,
    service: Service,
    uri: Annotated[str, Query()],
) -> Response:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        blob = await service.media(session, room, uri)
    log_security_event(
        SecuritySignal.ATTACHMENT_DOWNLOADED,
        tenant_id=tenant_id,
        actor_user_id=user.id,
        target_type="room",
        target_id=room_id,
        agent_id=None,
        room_id=room_id,
        details={"media_uri": uri, "size": len(blob.data)},
    )
    return Response(
        content=blob.data,
        media_type=blob.content_type or "application/octet-stream",
        headers={
            "Cache-Control": "private, no-store",
            **untrusted_file_headers(blob.filename, blob.content_type, "attachment"),
        },
    )


@router.get("/{room_id}/members", response_model=MemberList)
async def list_members(room_id: str, user: CurrentUser, service: Service) -> MemberList:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        return await _member_list(service, session, room)


@router.get("/{room_id}/commands", response_model=ChatCommands)
async def list_commands(
    room_id: str,
    user: CurrentUser,
    service: Service,
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> ChatCommands:
    """The room commands a member can type here (`!name`), as the platforms'
    command lists show them: those this server has (`commands_for`) that do
    something and are not hidden."""
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        await service.require_member(session, tenant_id, user, room_id)
    return ChatCommands(
        commands=[
            ChatCommand(
                name=command.name,
                description=command.description,
                usage=" ".join(
                    [
                        f"!{command.name}",
                        *(f"<{arg.name}>" for arg in command.args_spec),
                    ]
                ),
            )
            for command in commands_for(config.feature_flags)
            if command.handler is not None
            and not command.hidden
            and command.description.strip()
        ]
    )


@router.post("/{room_id}/members", response_model=MemberList)
async def add_member(
    room_id: str, req: AddMemberRequest, user: CurrentUser, service: Service
) -> MemberList:
    """Manager only, and the one route a non-member may call: a manager may
    add themselves to a room they manage."""
    tenant_id = require_tenant_id()
    room = await service.add_member(tenant_id, user, room_id, req.user_id)
    async with tenant_session(service.session_factory, tenant_id) as session:
        return await _member_list(service, session, room)


@router.delete("/{room_id}/members/{member_user_id}", status_code=204)
async def remove_member(
    room_id: str, member_user_id: str, user: CurrentUser, service: Service
) -> Response:
    await service.remove_member(require_tenant_id(), user, room_id, member_user_id)
    return Response(status_code=204)


@router.post("/{room_id}/agents", response_model=ChatEnvelope)
async def add_agent(
    room_id: str, req: AddAgentRequest, user: CurrentUser, service: Service
) -> ChatEnvelope:
    """Manager only, and only an agent the manager may use in this room."""
    tenant_id = require_tenant_id()
    room = await service.add_agent(tenant_id, user, room_id, req.agent_id)
    async with tenant_session(service.session_factory, tenant_id) as session:
        return ChatEnvelope(
            chat=await _summary(service, session, tenant_id, user, room)
        )


@router.delete("/{room_id}/agents/{agent_id}", status_code=204)
async def remove_agent(
    room_id: str, agent_id: str, user: CurrentUser, service: Service
) -> Response:
    await service.remove_agent(require_tenant_id(), user, room_id, agent_id)
    return Response(status_code=204)


class ReadRequest(CamelModel):
    seq: int


@router.put("/{room_id}/read", status_code=204)
async def mark_read(
    room_id: str, req: ReadRequest, user: CurrentUser, service: Service
) -> Response:
    """The caller has been shown the chat up to `seq`; never moves back."""
    await service.mark_read(require_tenant_id(), user, room_id, req.seq)
    return Response(status_code=204)


@router.put("/{room_id}/hidden", status_code=204)
async def hide_chat(room_id: str, user: CurrentUser, service: Service) -> Response:
    await service.set_hidden(require_tenant_id(), user, room_id, True)
    return Response(status_code=204)


@router.delete("/{room_id}/hidden", status_code=204)
async def unhide_chat(room_id: str, user: CurrentUser, service: Service) -> Response:
    await service.set_hidden(require_tenant_id(), user, room_id, False)
    return Response(status_code=204)


@router.post("/{room_id}/archive", status_code=204)
async def archive_chat(room_id: str, user: CurrentUser, service: Service) -> Response:
    await service.archive(require_tenant_id(), user, room_id)
    return Response(status_code=204)


@router.post("/{room_id}/unarchive", status_code=204)
async def unarchive_chat(room_id: str, user: CurrentUser, service: Service) -> Response:
    await service.unarchive(require_tenant_id(), user, room_id)
    return Response(status_code=204)


# ── Live updates ─────────────────────────────────────────────────────────────


def parse_after(raw: str | None) -> dict[str, int]:
    """`roomId:seq,roomId:seq` → `{roomId: seq}`."""
    cursors: dict[str, int] = {}
    for item in (raw or "").split(","):
        if not item:
            continue
        room_id, sep, seq = item.rpartition(":")
        if not sep or not room_id:
            raise HTTPException(422, f"Malformed cursor: {item!r}")
        try:
            cursors[room_id] = int(seq)
        except ValueError as exc:
            raise HTTPException(422, f"Malformed cursor: {item!r}") from exc
    return cursors


def _frame(event: str, data: object) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _removed(room_id: str, reason: RemovalReason) -> bytes:
    """`chat.removed`: "access" when the caller lost the room (membership,
    tenant role), "unlisted" when they are still a member but it no longer
    qualifies for the list (no agents left, archived)."""
    return _frame("chat.removed", {"roomId": room_id, "reason": reason})


class _ChatStream:
    """One caller's live view of their chats.

    Every wake-up re-reads what the caller may see before reading anything
    else, so a removal from a room or from the tenant ends that room's events
    at once. Database sessions are opened per pass and closed before waiting,
    and a pass holds one only in a slot of the process's
    (`ChatService.stream_reads`). The rows of a room that woke many streams
    are read once and shared between them.
    """

    def __init__(
        self,
        service: ChatService,
        tenant_id: str,
        user: User,
        after: dict[str, int],
        room_kind: str | None,
    ) -> None:
        self.service = service
        self.tenant_id = tenant_id
        self.user = user
        self.after = after
        # Rooms of another kind are none of this stream's: not followed, not
        # announced, and removed as "access" when named in `after`.
        self.room_kind = room_kind
        self.cursors: dict[str, int] = {}
        self.announced: set[str] = set()
        self.sent: dict[str, dict[str, Any]] = {}
        self.resummarize = False
        self.resummarize_rooms: set[str] = set()
        # The rooms rung since the last pass took them, each with when it was
        # last rung, on the monotonic clock: a row shared from another
        # stream's read is taken only from a read that began after it.
        self.dirty: dict[str, float] = {}
        self.wake = asyncio.Event()

    async def on_room(self, room_id: str) -> None:
        self.dirty[room_id] = time.monotonic()
        self.wake.set()

    def take_rung(self) -> dict[str, float]:
        """The rooms rung since this was last called, and clear the wake-up."""
        rung, self.dirty = self.dirty, {}
        self.wake.clear()
        return rung

    def on_memberships(self, room_ids: list[str] | None) -> None:
        if room_ids is None:
            self.resummarize = True
        else:
            self.resummarize_rooms.update(room_ids)
        self.wake.set()

    def close(self) -> None:
        for room_id in self.cursors:
            self.service.listener.unsubscribe(room_id, self.on_room)
        self.cursors.clear()

    def _untrack(self, room_id: str, reason: RemovalReason) -> bytes:
        self.service.listener.unsubscribe(room_id, self.on_room)
        self.cursors.pop(room_id, None)
        self.sent.pop(room_id, None)
        return _removed(room_id, reason)

    async def first_pass(self) -> tuple[list[bytes], bool]:
        """The first catch-up, once a first-pass slot is free. The wait is not
        shielded, so a stream whose client went while it queued leaves without
        reading; the read is, once it holds the slot."""
        async with self.service.stream_reads.first_slot():
            return await finish_shielded(self.refresh(None, initial=True))

    async def refresh(
        self, read: dict[str, float] | None, initial: bool
    ) -> tuple[list[bytes], bool]:
        """Frames for what changed, and whether the stream may continue.

        `read` names the rooms to read new messages from, each with when it
        was rung (`take_rung`); None reads all, and first brings the caller's
        agent-owner memberships up to date.
        """
        service = self.service
        # A first catch-up is not held to the slots: it pages through every
        # room that moved, so after a deploy reconnects every Console the
        # catch-ups would take every slot and hold up the open streams' wakes.
        # It waits for a first-pass slot instead (`first_pass`).
        slot: contextlib.AbstractAsyncContextManager[None] = (
            contextlib.nullcontext() if initial else service.stream_reads.slot()
        )
        async with slot:
            if read is None:
                await service.sync_owned_rooms(self.tenant_id, self.user.id)
            return await self._refresh(read, initial)

    async def _refresh(
        self, read: dict[str, float] | None, initial: bool
    ) -> tuple[list[bytes], bool]:
        frames: list[bytes] = []
        service = self.service
        async with tenant_session(service.session_factory, self.tenant_id) as session:
            # Taken once the pass has its slot, so whatever woke the stream
            # while it waited for one is answered by this pass rather than by
            # another right after it.
            rung = self.take_rung()
            if read is not None:
                read = {**read, **rung}
            resummarize, self.resummarize = self.resummarize, False
            resummarize_rooms, self.resummarize_rooms = self.resummarize_rooms, set()
            if not await service.has_tenant_role(session, self.tenant_id, self.user.id):
                frames.extend(
                    self._untrack(room_id, "access") for room_id in list(self.cursors)
                )
                frames.extend(
                    _removed(room_id, "access") for room_id in self.after if initial
                )
                return frames, False
            # Woken by its rooms alone, the stream checks those rooms: the
            # caller's others are re-read when their chats change and on the
            # timer.
            checked: set[str] | None = (
                set(read)
                if read is not None
                and not initial
                and not resummarize
                and not resummarize_rooms
                else None
            )
            # Which rooms the caller is in and which are chats, as ids: a
            # pass that finds nothing to say reads no room's row.
            member_rooms = await service.member_rooms(
                session, self.user.id, self.room_kind, checked
            )
            readable = {room.id for room in member_rooms}
            listed = {room.id for room in member_rooms if room.listed}
            for room_id in [
                r
                for r in self.cursors
                if r not in readable and (checked is None or r in checked)
            ]:
                frames.append(self._untrack(room_id, "access"))
            if initial:
                for room_id in self.after:
                    if room_id not in readable:
                        frames.append(_removed(room_id, "access"))
                    elif room_id not in listed:
                        frames.append(_removed(room_id, "unlisted"))
            for room_id in [
                r for r in self.announced if r in readable and r not in listed
            ]:
                frames.append(_removed(room_id, "unlisted"))
                self.announced.discard(room_id)
                self.sent.pop(room_id, None)
            new = [room.id for room in member_rooms if room.id not in self.cursors]
            heads = (
                await service.head_seqs(
                    session, [r for r in new if r not in self.after]
                )
                if initial
                else {}
            )
            announce: list[str] = []
            for room_id in new:
                if initial and room_id in self.after:
                    self.cursors[room_id] = self.after[room_id]
                    if room_id in listed:
                        self.announced.add(room_id)
                else:
                    if room_id in listed:
                        announce.append(room_id)
                    # A room joined since the stream opened is followed from
                    # where the caller joined it, so whatever was said before
                    # the stream noticed it is still sent.
                    self.cursors[room_id] = (
                        heads[room_id]
                        if initial
                        else await service.read_position(session, self.user.id, room_id)
                    )
                service.listener.subscribe(room_id, self.on_room)
            for room_id in [room.id for room in member_rooms if room.listed]:
                if room_id not in announce and (
                    room_id not in self.announced
                    or resummarize
                    or room_id in resummarize_rooms
                ):
                    announce.append(room_id)
            to_read = [
                room_id
                for room_id in (list(self.cursors) if read is None else read)
                if room_id in readable
            ]
            # One look at which rooms moved past their cursors, then reads only
            # those: a recheck of quiet rooms costs one query, and fetches none.
            moved = await service.moved_rooms(
                session, {room_id: self.cursors[room_id] for room_id in to_read}
            )
            reading = [room_id for room_id in to_read if room_id in moved]
            rooms = await service.rooms_by_id(session, set(announce))
            # A room deleted, or left, since `member_rooms` read it is gone for
            # this pass; the next one untracks it.
            announce = [room_id for room_id in announce if room_id in rooms]
            frames.extend(
                await self._announce(session, [rooms[room_id] for room_id in announce])
            )
            self.announced.update(announce)
            for room_id in reading:
                frames.extend(
                    await self._read(
                        session,
                        room_id,
                        read.get(room_id) if read is not None else None,
                    )
                )
        return frames, True

    async def _announce(self, session: AsyncSession, rooms: list[Room]) -> list[bytes]:
        """`chat` frames for the rooms whose summary differs from the last sent."""
        frames: list[bytes] = []
        for room, summary in zip(
            rooms,
            await _summaries(self.service, session, self.tenant_id, self.user, rooms),
            strict=True,
        ):
            dump = summary.model_dump(by_alias=True)
            if self.sent.get(room.id) == dump:
                continue
            self.sent[room.id] = dump
            frames.append(_frame("chat", dump))
        return frames

    async def _read(
        self, session: AsyncSession, room_id: str, rung_at: float | None
    ) -> list[bytes]:
        """The room's rows past this stream's cursor, as frames. Pages read for
        another stream are taken when they were read after the room was rung
        here (`rung_at`); a room read for any other reason is read here."""
        frames: list[bytes] = []
        while True:
            after = self.cursors[room_id]
            page = await self.service.stream_reads.page(
                self.tenant_id,
                room_id,
                after,
                rung_at,
                partial(_page, self.service, session, room_id, after),
            )
            if page.last_seq is None:
                return frames
            self.cursors[room_id] = page.last_seq
            frames.extend(page.frames)
            if not page.full:
                return frames


async def _page(
    service: ChatService, session: AsyncSession, room_id: str, after_seq: int
) -> Page:
    """The room's rows after `after_seq`, rendered as every member's stream
    sends them: what a member sees of a row does not depend on who they are.
    The room's own row is read here, once for every stream taking the page."""
    rows = await service.messages_after(session, room_id, after_seq, _CATCH_UP_PAGE)
    if not rows:
        return Page(frames=(), last_seq=None, full=False)
    room = (await service.rooms_by_id(session, {room_id})).get(room_id)
    if room is None:
        # Deleted since its rows were read: the next pass untracks it.
        return Page(frames=(), last_seq=None, full=False)
    frames: dict[int, bytes] = {
        message.seq: _frame("message", message.model_dump(by_alias=True))
        for message in await chat_messages(session, room, rows)
    }
    frames.update(await _item_frames(session, room_id, rows))
    return Page(
        frames=tuple(frames[seq] for seq in sorted(frames)),
        last_seq=rows[-1].seq,
        full=len(rows) >= _CATCH_UP_PAGE,
    )


async def _item_frames(
    session: AsyncSession, room_id: str, rows: list[Message]
) -> dict[int, bytes]:
    """By `seq`, a frame for each item change among `rows`: `item` with the
    item as it is now, or `item.removed` once it is gone from the room."""
    changes = [row for row in rows if row.event_type == ITEM_EVENT_TYPE]
    if not changes:
        return {}
    current = await _ROOM_ITEMS.get_by_ids(
        session, list({str(row.content.get("item_id")) for row in changes})
    )
    frames: dict[int, bytes] = {}
    for row in changes:
        item_id = str(row.content.get("item_id"))
        found = current.get(item_id)
        if found is None or found[0].room_id != room_id:
            frames[row.seq] = _frame(
                "item.removed", {"roomId": room_id, "seq": row.seq, "itemId": item_id}
            )
        else:
            frames[row.seq] = _frame(
                "item",
                {
                    "roomId": room_id,
                    "seq": row.seq,
                    "item": RoomItemView.of(*found).model_dump(by_alias=True),
                },
            )
    return frames


async def chat_events(
    service: ChatService,
    tenant_id: str,
    user: User,
    after: dict[str, int],
    *,
    room_kind: str | None,
    ping_seconds: float,
    recheck_seconds: float,
    reread_seconds: float,
    session_current: Callable[[], Coroutine[Any, Any, bool]],
) -> AsyncIterator[bytes]:
    """The caller's chat events as SSE frames, for the rooms of `room_kind`
    (or of none).

    Catches every member room up from its cursor in `after`, says `ready`,
    then pushes as rooms move. A room the caller joined since is announced as
    `chat` and followed from its head; one that leaves the list is `chat.removed`.
    A change to a room's items is `item` (or `item.removed`), never a message.
    A change to the caller's chats wakes the stream at once, whichever process
    made it (`chats/signals.py`). A re-read every `reread_seconds` recovers
    anything a missed notification or a missed signal left behind. The stream
    ends once the caller's session no longer `session_current`, asked every
    `recheck_seconds`.
    """
    stream = _ChatStream(service, tenant_id, user, after, room_kind)
    service.watch_memberships(tenant_id, user.id, stream.on_memberships)
    try:
        frames, alive = await stream.first_pass()
        for frame in frames:
            yield frame
        if not alive:
            return
        yield _frame("ready", {})
        now = time.monotonic()
        next_ping = now + ping_seconds
        next_recheck = now + recheck_seconds
        next_reread = now + reread_seconds
        last_pass = now
        while True:
            timeout = max(
                0.0, min(next_ping, next_recheck, next_reread) - time.monotonic()
            )
            try:
                await asyncio.wait_for(stream.wake.wait(), timeout=timeout)
            except TimeoutError:
                pass
            now = time.monotonic()
            if now >= next_ping:
                next_ping = now + ping_seconds
                yield b": ping\n\n"
            if now >= next_recheck:
                if not await finish_shielded(session_current()):
                    return
                next_recheck = now + recheck_seconds
            read: dict[str, float] | None
            if now >= next_reread:
                next_reread = now + reread_seconds
                read = None
            elif stream.wake.is_set():
                # Whatever rings in the meantime is read in the same pass.
                await asyncio.sleep(max(0.0, last_pass + COALESCE_SECONDS - now))
                read = stream.take_rung()
            else:
                continue
            frames, alive = await finish_shielded(stream.refresh(read, initial=False))
            last_pass = time.monotonic()
            for frame in frames:
                yield frame
            if not alive:
                return
    finally:
        service.unwatch_memberships(tenant_id, user.id, stream.on_memberships)
        stream.close()


async def chat_activity_events(
    service: ChatService,
    tenant_id: str,
    user: User,
    *,
    room_kind: str | None,
    ping_seconds: float,
    recheck_seconds: float,
    reread_seconds: float,
    queue_max: int,
    session_current: Callable[[], Coroutine[Any, Any, bool]],
) -> AsyncIterator[bytes]:
    """Turn steps and approval requests of the rooms of `room_kind` (or of
    none) the caller may read, as SSE.

    Says `ready` once subscribed, so a snapshot fetched after it misses
    nothing. Only changes in the caller's rooms wake the stream; the rooms are
    re-read when the caller's chats change, on a resync and every
    `reread_seconds`. Readability is still checked on every change, so
    leaving a room stops its frames at once. `resync` means changes may have
    been missed (the listener reconnected, this connection fell behind, or the
    caller joined a room): reload snapshots. Each re-read first ends the
    stream if the caller's session no longer `session_current`, as does the
    check every `recheck_seconds`. The first read waits for a first-pass slot
    and the re-reads after it hold their connection in a slot, each shared
    with the chat streams (`ChatService.stream_reads`). A change's own read
    does not: steps posted quickly would queue past `queue_max` behind the chat
    streams' wakes, and the resync that follows costs more than the reads it
    saved.
    """
    queue: asyncio.Queue[object] = asyncio.Queue(maxsize=queue_max)
    # Whether a re-read of the caller's rooms is already queued: however many
    # changes to their chats arrive before it is taken, it is one re-read.
    memberships_queued = False

    def resync() -> None:
        nonlocal memberships_queued
        while not queue.empty():
            queue.get_nowait()
        memberships_queued = False
        queue.put_nowait(_RESYNC)

    def put(item: object) -> None:
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            resync()

    async def on_change(change: Change) -> None:
        put(change)

    async def on_resync() -> None:
        resync()

    def on_memberships(_room_ids: list[str] | None) -> None:
        nonlocal memberships_queued
        # Whichever rooms changed, the readable set is read again.
        if not memberships_queued:
            memberships_queued = True
            put(_MEMBERSHIPS)

    service.watch_memberships(tenant_id, user.id, on_memberships)
    subscription: RoomSubscription | None = None
    # Per-connection, so a turn reread on every change resends only moved steps.
    sent: dict[tuple[str, str, str, str], int] = {}
    try:
        # Queued for a first-pass slot unshielded, as a chat stream's first
        # catch-up is (`_ChatStream.first_pass`).
        async with service.stream_reads.first_slot():
            await finish_shielded(service.sync_owned_rooms(tenant_id, user.id))
            rooms = await finish_shielded(
                _readable_room_ids(service, tenant_id, user, room_kind)
            )
        if rooms is None:
            return
        subscription = service.activity_listener.subscribe_rooms(
            tenant_id, rooms, on_change, on_resync
        )
        yield _frame("ready", {})
        now = time.monotonic()
        next_ping = now + ping_seconds
        next_recheck = now + recheck_seconds
        next_reread = now + reread_seconds
        while True:
            timeout = max(
                0.0, min(next_ping, next_recheck, next_reread) - time.monotonic()
            )
            item: object = None
            with contextlib.suppress(TimeoutError):
                item = await asyncio.wait_for(queue.get(), timeout=timeout)
            if item is _MEMBERSHIPS:
                memberships_queued = False
            now = time.monotonic()
            if now >= next_ping:
                next_ping = now + ping_seconds
                yield b": ping\n\n"
            if now >= next_recheck:
                if not await finish_shielded(session_current()):
                    return
                next_recheck = now + recheck_seconds
            reread = now >= next_reread
            if reread:
                next_reread = now + reread_seconds
            if reread or item is _RESYNC or item is _MEMBERSHIPS:
                current = await finish_shielded(
                    _readable_room_ids(
                        service, tenant_id, user, room_kind, slotted=True
                    )
                )
                if current is None:
                    return
                subscription.set_rooms(current)
                added = current - rooms
                rooms = current
                if item is _RESYNC or added:
                    sent.clear()
                    yield _frame("resync", {})
            if isinstance(item, Change):
                if len(sent) > _ACTIVITY_SENT_MAX:
                    # Forgetting only resends steps the client already holds.
                    sent.clear()
                frames = await finish_shielded(
                    _activity_frames(service, tenant_id, user, room_kind, item, sent)
                )
                if frames is None:
                    return
                for frame in frames:
                    yield frame
    finally:
        if subscription is not None:
            subscription.close()
        service.unwatch_memberships(tenant_id, user.id, on_memberships)


async def _readable_room_ids(
    service: ChatService,
    tenant_id: str,
    user: User,
    room_kind: str | None,
    *,
    slotted: bool = False,
) -> set[str] | None:
    """The rooms of `room_kind` the caller may read now; None once the caller
    has no tenant role, which ends the stream. In a slot when `slotted`: a
    stream's first read is not, as a chat stream's first catch-up is not."""
    slot: contextlib.AbstractAsyncContextManager[None] = (
        service.stream_reads.slot() if slotted else contextlib.nullcontext()
    )
    async with (
        slot,
        tenant_session(service.session_factory, tenant_id) as session,
    ):
        if not await service.has_tenant_role(session, tenant_id, user.id):
            return None
        return {
            room.id
            for room in await service.readable_rooms(session, user.id, room_kind)
        }


async def _activity_frames(
    service: ChatService,
    tenant_id: str,
    user: User,
    room_kind: str | None,
    change: Change,
    sent: dict[tuple[str, str, str, str], int],
) -> list[bytes] | None:
    """Frames for one change, if the caller may read its room now and it is
    of `room_kind`; None once the caller has no tenant role, which ends the
    stream.

    Reads only what moved: an announcement naming its step reads that one
    row, and none at all when a revision at least as new was already sent, so
    a burst of updates to a step is coalesced into the first read of it. An
    announcement from before steps were named rereads the turn."""
    if change.kind == "activity" and change.item_id is not None:
        key = (change.agent_id, change.session_id, change.key, change.item_id)
        if change.revision is not None and sent.get(key, -1) >= change.revision:
            return []
    async with tenant_session(service.session_factory, tenant_id) as session:
        member, reads = await service.reads_room(
            session, tenant_id, user.id, change.room_id, room_kind
        )
        if not member:
            return None
        if not reads:
            return []
        if change.kind == "activity":
            if change.item_id is not None:
                item = await service.turn_item(
                    session,
                    change.agent_id,
                    change.session_id,
                    change.key,
                    change.item_id,
                )
                rows = [item] if item is not None else []
                if item is not None and shown_by_its_turn(item):
                    # Judged with its turn (`shown_rows`), and sent alone.
                    rows = await service.turn_items(
                        session, change.agent_id, change.session_id, change.key
                    )
            else:
                rows = await service.turn_items(
                    session, change.agent_id, change.session_id, change.key
                )
            rows = [row for row in rows if row.room_id == change.room_id]
            room = await session.get(Room, change.room_id) if rows else None
            if room is None:
                return []
            viewer = await service.activity_viewer(session, user, room, rows)
            frames = []
            for view in activity_views(rows, viewer):
                if change.item_id is not None and view.item_id != change.item_id:
                    continue
                key = (view.agent_id, view.session_id, view.turn_id, view.item_id)
                if sent.get(key, -1) < view.revision:
                    sent[key] = view.revision
                    frames.append(
                        _frame("activity", view.model_dump(mode="json", by_alias=True))
                    )
            return frames
        request = await service.approval(
            session, change.agent_id, change.session_id, change.key
        )
        if request is None or request.room_id != change.room_id:
            return []
        approval = ApprovalRequestView.of(request)
        return [_frame("approval", approval.model_dump(mode="json", by_alias=True))]
