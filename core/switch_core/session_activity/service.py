"""Record what a session's host reports, and check answers to its requests.

The host owns the session. This service keeps only what messaging platforms
draw and what must be checked when a person answers: each turn's steps and the
requests a session waits on. Each call is one short transaction over small
rows.

An answer is accepted from anyone who may address the agent — the agent's
addressing policy, judged in the request's room — and only while the request
is open, unexpired, and the answer fits what was asked.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

from switch_core.addressing import allows_on_behalf_of, parse_policy
from switch_core.announcer import Announcer
from switch_core.box_cluster import box_cluster_on
from switch_core.db.models import (
    APPROVAL_REQUEST_KINDS,
    SESSION_ACTIVITY_KINDS,
    Agent,
    AgentSessionActivityItem,
    ApprovalRequest,
    Client,
    ExternalUser,
    UsageMetric,
    require_tenant_id,
)
from switch_core.db.notify_ddl import SET_WRITER_ANNOUNCES
from switch_core.db.session_activity_notify_ddl import (
    SESSION_ACTIVITY_CHANNEL,
    session_activity_item_announcement,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_session_store import AgentSessionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_reviewer_store import RoomReviewerStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.session_activity_store import (
    TURN_ITEM_ID,
    AgentSessionActivityStore,
    ApprovalRequestStore,
)
from switch_core.db.stores.usage_store import UsageStore
from switch_core.delivery.addressing import AddressingResolver
from switch_core.process_lease import LEASE_TTL
from switch_core.session_activity.turn_telemetry import (
    TURN_ERROR_KINDS,
    Settled,
    is_reporting,
    report_approval_answered,
    report_approval_requested,
    report_turn_ended,
)
from switch_core.sessions.contract import (
    ORPHANED_SUBAGENT_TEXT,
    TURN_ENDED,
    ApprovalResult,
    QuestionsResult,
    RequestResult,
    TurnCompaction,
    TurnContext,
)
from switch_core.sessions.errors import SessionError
from switch_core.telemetry.attribution import current_attribution

logger = logging.getLogger(__name__)
# The trigger then leaves the steps this transaction writes to the caller,
# which announces them after its commit (`WRITER_ANNOUNCES_SETTING`).
_WRITER_ANNOUNCES = text(f"SELECT {SET_WRITER_ANNOUNCES}")

MAX_TITLE_CHARS = 500
MAX_ID_CHARS = 200
# How much of an agent's background work a turn's row keeps.
MAX_BACKGROUND_TASKS = 20
MAX_TEXT_CHARS = 8000
MAX_DETAIL_CHARS = 4000
MAX_OPTIONS = 10
MAX_QUESTIONS = 50
MAX_QUESTION_OPTIONS = 50
MAX_CUSTOM_ANSWER_CHARS = 4000
MAX_MODEL_CHARS = 200
MAX_MODELS_PER_TURN = 50
MAX_COMPACTIONS_PER_TURN = 50
# The most model names one agent's token usage is counted under in one hour,
# the period a usage row covers. A turn naming another that hour is counted
# under `OTHER_MODELS` rather than adding rows of its own.
MAX_MODELS_PER_AGENT_PER_HOUR = 20
OTHER_MODELS = "(other models)"
_TOKEN_METRICS = (
    UsageMetric.INPUT_TOKENS,
    UsageMetric.OUTPUT_TOKENS,
    UsageMetric.CACHE_READ_TOKENS,
    UsageMetric.CACHE_WRITE_TOKENS,
)
# A host counts in JavaScript numbers, exact only up to 2**53 - 1.
MAX_TOKENS = 2**53 - 1
# What the host sends inside a question is not truncated by the host, so it is
# cut here to what any platform can show rather than refused.
_QUESTION_TITLE_CHARS = 500
_QUESTION_PROMPT_CHARS = 4000
_OPTION_LABEL_CHARS = 500
_OPTION_DESCRIPTION_CHARS = 1000
# A request nobody answers must not hold a session forever, and one that
# outlives a working day is no longer the question anyone is looking at.
MAX_APPROVAL_LIFETIME = timedelta(hours=24)
NOTICE_PREFIX = "notice:"
# A turn left queued or running by a host that went away (it crashed, or its
# provider failed before it reported the turn's end) is ended once its agent is
# offline and nothing in it has moved for this long, so no one is shown it as
# still working. A live session's turn is never ended here.
ORPHANED_TURN_QUIET = timedelta(minutes=10)
# Longer when the agent is still connected and only the turn's own session
# went quiet: a tool can run that long without a step to report.
ORPHANED_SESSION_QUIET = timedelta(minutes=30)
ORPHANED_TURN_TEXT = (
    "Ended by Switch: the agent's session went away before this turn finished."
)

ITEM_STATUSES: dict[str, frozenset[str]] = {
    "turn": frozenset({"queued", "running", "completed", "interrupted", "error"}),
    "user-message": frozenset({"in-progress", "completed", "failed", "declined"}),
    "assistant-message": frozenset({"in-progress", "completed", "failed", "declined"}),
    "tool-activity": frozenset({"in-progress", "completed", "failed", "declined"}),
    "notice": frozenset({"info", "warning", "error"}),
}

Decision = Literal["accept", "acceptForSession", "decline", "cancel"]
DECISIONS: tuple[Decision, ...] = ("accept", "acceptForSession", "decline", "cancel")
RequestKind = Literal["approval", "questions"]


@dataclass(frozen=True)
class TokenSpend:
    """Tokens one model spent in a turn. `model` is empty when the provider
    ran its default without naming it."""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int


@dataclass(frozen=True)
class ApprovalOption:
    id: str
    label: str
    # What choosing it means. Platforms style the control by it (a decline is
    # drawn as the dangerous one) and a typed "yes" or "no" resolves by it.
    decision: Decision


@dataclass(frozen=True)
class QuestionOption:
    id: str
    label: str
    description: str | None


@dataclass(frozen=True)
class Question:
    id: str
    title: str
    prompt: str
    options: list[QuestionOption]
    multi_select: bool
    allow_custom_answer: bool


@dataclass(frozen=True)
class PlatformPerson:
    """Someone answering from a messaging platform, by their room identity (mxid)."""

    mxid: str

    @property
    def recorded_as(self) -> str:
        return self.mxid


@dataclass(frozen=True)
class SwitchUser:
    """A signed-in Switch user answering from Switch Console or the web."""

    user_id: str

    @property
    def recorded_as(self) -> str:
        return f"user:{self.user_id}"


Answerer = PlatformPerson | SwitchUser


class AgentSessionActivityService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        telemetry: TelemetryService | None,
    ) -> None:
        self._sessions = session_factory
        self._telemetry = telemetry
        self._approvals = ApprovalRequestStore()
        self._activity = AgentSessionActivityStore()
        self._usage = UsageStore()
        self._rooms = RoomStore()
        self._external_users = ExternalUserStore()
        self._addressing = AddressingResolver(
            room_store=self._rooms,
            room_role_store=RoomRoleStore(),
            client_store=ClientStore(),
            agent_store=AgentStore(),
            external_user_store=self._external_users,
            # Only role mentions consult liveness; a permission check never does.
            live_connection_ids=set,
        )

    # ── Turn steps ────────────────────────────────────────────────────────────

    async def report_item(
        self,
        agent_id: str,
        session_id: str,
        *,
        turn_id: str,
        item_id: str,
        kind: str,
        revision: int,
        status: str,
        title: str,
        text: str,
        command_id: str | None,
        room_id: str | None,
        thread_id: str | None,
        message_id: str | None,
        occurred_at: datetime,
        usage: list[TokenSpend],
        subagent: bool = False,
        delivery: str | None = None,
        error_kind: str | None = None,
        description: str | None = None,
        tool: str | None = None,
        target_room_id: str | None = None,
        output_tokens: int | None = None,
        background: list[dict[str, str]] | None = None,
        context: TurnContext | None = None,
        compactions: list[TurnCompaction] | None = None,
        announcer: Announcer | None = None,
    ) -> bool:
        """Record one step of a turn. False when a revision at least as new is stored.

        `usage` is what the turn spent, and only a turn's own row, reported as
        ended, carries it. `error_kind` is why a turn ended in an error, as
        its host read the provider's failure, and only that row carries it.
        `context` (how full the provider's context was as the turn ended) and
        `compactions` (those it made during the turn) are an ended turn's
        own too, and are kept with its row.
        The first report of a turn's end is counted (`turn_ended`).

        With an `announcer`, the step is announced through it once its
        transaction has committed, and the trigger sends nothing from inside
        it (`announcer.py`); without one, the trigger announces it.
        """
        if kind not in SESSION_ACTIVITY_KINDS:
            raise SessionError("INVALID_EVENT", f"Unknown activity kind: {kind}")
        if subagent and kind != "tool-activity":
            raise SessionError(
                "INVALID_EVENT", "Only tool activity can describe a subagent."
            )
        if delivery is not None and (
            kind != "user-message" or delivery not in ("steered", "queued")
        ):
            raise SessionError(
                "INVALID_EVENT",
                "Only a person's message says how it was delivered: steered or queued.",
            )
        if description is not None and kind != "tool-activity":
            raise SessionError(
                "INVALID_EVENT", "Only a tool call carries the agent's description."
            )
        if tool is not None and kind != "tool-activity":
            raise SessionError(
                "INVALID_EVENT", "Only a tool call names the tool it called."
            )
        if tool is not None and len(tool) > MAX_TITLE_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A tool's name is at most {MAX_TITLE_CHARS} characters.",
            )
        if target_room_id is not None and kind != "tool-activity":
            raise SessionError("INVALID_EVENT", "Only a tool call names a target room.")
        if target_room_id is not None and len(target_room_id) > MAX_ID_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A target room id is at most {MAX_ID_CHARS} characters.",
            )
        if description is not None and len(description) > MAX_TITLE_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A step's description is at most {MAX_TITLE_CHARS} characters.",
            )
        if output_tokens is not None and (kind != "turn" or output_tokens < 0):
            raise SessionError(
                "INVALID_EVENT",
                "Only the turn's own row counts the tokens written, never negative.",
            )
        if background is not None and kind != "turn":
            raise SessionError(
                "INVALID_EVENT",
                "Only the turn's own row carries the background work.",
            )
        if background is not None and len(background) > MAX_BACKGROUND_TASKS:
            raise SessionError(
                "INVALID_EVENT",
                f"At most {MAX_BACKGROUND_TASKS} background tasks are reported.",
            )
        if status not in ITEM_STATUSES[kind]:
            raise SessionError(
                "INVALID_EVENT", f"{status!r} is not a status of a {kind} row."
            )
        if (item_id == TURN_ITEM_ID) != (kind == "turn"):
            raise SessionError(
                "INVALID_EVENT",
                f"Only the turn's own row has item id {TURN_ITEM_ID!r}.",
            )
        if kind == "notice" and not item_id.startswith(NOTICE_PREFIX):
            raise SessionError(
                "INVALID_EVENT", f"A notice's item id starts with {NOTICE_PREFIX!r}."
            )
        if command_id is not None and kind != "turn":
            raise SessionError(
                "INVALID_EVENT", "Only the turn's own row carries a command id."
            )
        if revision < 0:
            raise SessionError("INVALID_EVENT", "A revision is never negative.")
        if usage and not (kind == "turn" and status in TURN_ENDED):
            raise SessionError(
                "INVALID_EVENT", "Only an ended turn's own row carries its usage."
            )
        if (context is not None or compactions) and not (
            kind == "turn" and status in TURN_ENDED
        ):
            raise SessionError(
                "INVALID_EVENT",
                "Only an ended turn's own row says how full its context was.",
            )
        if compactions and len(compactions) > MAX_COMPACTIONS_PER_TURN:
            raise SessionError(
                "INVALID_EVENT",
                f"A turn reports at most {MAX_COMPACTIONS_PER_TURN} compactions.",
            )
        if error_kind is not None and not (
            kind == "turn" and status == "error" and error_kind in TURN_ERROR_KINDS
        ):
            raise SessionError(
                "INVALID_EVENT",
                "Only a failed turn's own row says why it failed, as one of "
                f"{', '.join(TURN_ERROR_KINDS)}.",
            )
        if len(title) > MAX_TITLE_CHARS or len(text) > MAX_TEXT_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A step's title is at most {MAX_TITLE_CHARS} characters and its "
                f"text at most {MAX_TEXT_CHARS}.",
            )
        tenant_id = require_tenant_id()
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            if announcer is not None:
                await db.execute(_WRITER_ANNOUNCES)
            if room_id is not None:
                await self._require_member(db, agent_id, room_id)
            stored_target_room_id = target_room_id
            if stored_target_room_id is not None:
                target_found = await self._rooms.get_with_membership(
                    db, stored_target_room_id, agent_id
                )
                if target_found is None or not target_found[1]:
                    # Never store a non-member/unknown room id, but keep an
                    # empty-string sentinel on failed cross-room calls so
                    # Console can still show "couldn't post in another room".
                    stored_target_room_id = "" if status == "failed" else None
            prior_status, prior_background = (
                await self._activity.prior_for_update(
                    db, agent_id, session_id, turn_id, item_id
                )
                if kind == "turn"
                else (None, None)
            )
            if (
                kind == "turn"
                and prior_status in TURN_ENDED
                and status not in TURN_ENDED
                and box_cluster_on()
            ):
                # An ended turn stays ended: Core may have closed it for a box
                # that went away (session_activity/restart_sweep.py), and that
                # box's late report of the turn still running must not reopen
                # its card. That sweep runs only with a box cluster, so without
                # one a turn's report is taken as before boxes.
                return False
            try:
                moved = await self._activity.upsert(
                    db,
                    AgentSessionActivityItem(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        item_id=item_id,
                        kind=kind,
                        subagent=subagent,
                        delivery=delivery,
                        description=description,
                        tool=tool,
                        target_room_id=stored_target_room_id,
                        output_tokens=output_tokens,
                        background=background,
                        context_used_tokens=(
                            context.used_tokens if context is not None else None
                        ),
                        context_window_tokens=(
                            context.window_tokens if context is not None else None
                        ),
                        compactions=(
                            [c.model_dump() for c in compactions]
                            if compactions
                            else None
                        ),
                        revision=revision,
                        status=status,
                        title=title,
                        text=text,
                        command_id=command_id,
                        room_id=room_id,
                        thread_id=thread_id,
                        message_id=message_id,
                        occurred_at=occurred_at,
                    ),
                )
            except IntegrityError:
                if room_id is None:
                    raise
                # The room was deleted between the membership check and the insert.
                raise SessionError("NOT_FOUND", f"Room not found: {room_id}") from None
            ended = (
                moved
                and kind == "turn"
                and status in TURN_ENDED
                and prior_status not in TURN_ENDED
            )
            if moved and kind == "turn":
                await self._activity.mark_finished(
                    db,
                    agent_id,
                    session_id,
                    turn_id,
                    _ended_background(prior_background, background),
                )
                if prior_status is None:
                    await self._meter_turn(db, tenant_id, agent_id)
                if ended:
                    await self._meter_tokens(db, tenant_id, agent_id, usage)
        if moved and announcer is not None:
            announcer.announce(
                SESSION_ACTIVITY_CHANNEL,
                session_activity_item_announcement(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    session_id=session_id,
                    room_id=room_id,
                    turn_id=turn_id,
                    item_id=item_id,
                    revision=revision,
                ),
            )
        if ended:
            await report_turn_ended(
                self._telemetry,
                self._sessions,
                tenant_id=tenant_id,
                agent_id=agent_id,
                session_id=session_id,
                turn_id=turn_id,
                status=status,
                models=[spend.model for spend in usage],
                error_kind=error_kind,
                ended_at=occurred_at,
                source=current_attribution().source,
            )
        return moved

    async def _meter_turn(
        self, db: AsyncSession, tenant_id: str, agent_id: str
    ) -> None:
        """Count a turn the first time its host reports it, whatever its status.

        A turn has been paid for once it exists: one that errors or is
        interrupted still spent the model's time, so counting only the ones
        that complete would under-report exactly the runaway loops a budget is
        for.
        """
        await self._usage.record(
            db,
            tenant_id=tenant_id,
            metric=UsageMetric.TURNS,
            client_id=await self._agent_client_id(db, tenant_id, agent_id),
            model="",
            amount=1,
        )

    async def _meter_tokens(
        self,
        db: AsyncSession,
        tenant_id: str,
        agent_id: str,
        usage: list[TokenSpend],
    ) -> None:
        """Count what a turn spent, once: when its row first reports it ended.

        The counts are what the host says: a customer's own agent reports on
        itself, which is enough for a budget the customer sets for itself.
        """
        if not usage:
            return
        client_id = await self._agent_client_id(db, tenant_id, agent_id)
        usage = await self._within_model_bound(db, tenant_id, client_id, usage)
        # One agent's turns can end concurrently; upserting the counters in the
        # same order in each keeps two of them from deadlocking.
        for spend in sorted(usage, key=lambda s: s.model):
            for metric, amount in (
                (UsageMetric.INPUT_TOKENS, spend.input_tokens),
                (UsageMetric.OUTPUT_TOKENS, spend.output_tokens),
                (UsageMetric.CACHE_READ_TOKENS, spend.cache_read_tokens),
                (UsageMetric.CACHE_WRITE_TOKENS, spend.cache_write_tokens),
            ):
                if amount > 0:
                    await self._usage.record(
                        db,
                        tenant_id=tenant_id,
                        metric=metric,
                        client_id=client_id,
                        model=spend.model,
                        amount=amount,
                    )

    async def _within_model_bound(
        self,
        db: AsyncSession,
        tenant_id: str,
        client_id: str,
        usage: list[TokenSpend],
    ) -> list[TokenSpend]:
        """`usage` with every model past the agent's `MAX_MODELS_PER_AGENT_PER_HOUR`
        this hour counted under `OTHER_MODELS`, the spends under one name added
        together. One agent's turns ending at once take their turn here, so
        they cannot both add the last name allowed."""
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"usage-models:{tenant_id}:{client_id}"},
        )
        known = await self._usage.models_this_hour(
            db, tenant_id=tenant_id, client_id=client_id, metrics=_TOKEN_METRICS
        )
        totals: dict[str, TokenSpend] = {}
        overflowed = False
        for spend in usage:
            model = spend.model
            if model not in known:
                if len(known) < MAX_MODELS_PER_AGENT_PER_HOUR:
                    known.add(model)
                else:
                    model = OTHER_MODELS
                    overflowed = True
            held = totals.get(model)
            totals[model] = (
                TokenSpend(
                    model=model,
                    input_tokens=spend.input_tokens,
                    output_tokens=spend.output_tokens,
                    cache_read_tokens=spend.cache_read_tokens,
                    cache_write_tokens=spend.cache_write_tokens,
                )
                if held is None
                else TokenSpend(
                    model=model,
                    input_tokens=held.input_tokens + spend.input_tokens,
                    output_tokens=held.output_tokens + spend.output_tokens,
                    cache_read_tokens=held.cache_read_tokens + spend.cache_read_tokens,
                    cache_write_tokens=held.cache_write_tokens
                    + spend.cache_write_tokens,
                )
            )
        if overflowed:
            logger.warning(
                "Agent client %s named more than %d models this hour; usage past "
                "them is counted under %r",
                client_id,
                MAX_MODELS_PER_AGENT_PER_HOUR,
                OTHER_MODELS,
            )
        return list(totals.values())

    @staticmethod
    async def _agent_client_id(db: AsyncSession, tenant_id: str, agent_id: str) -> str:
        """The client an agent's usage is charged to, the identity every other
        metric is counted against."""
        client_id = await db.scalar(
            select(Agent.client_id).where(
                Agent.tenant_id == tenant_id, Agent.id == agent_id
            )
        )
        if client_id is None:
            raise SessionError("NOT_FOUND", f"Agent {agent_id} does not exist.")
        return client_id

    async def turn_items(
        self, agent_id: str, session_id: str, turn_id: str
    ) -> list[AgentSessionActivityItem]:
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            return await self._activity.turn(db, agent_id, session_id, turn_id)

    async def prune_activity(self, older_than: timedelta) -> int:
        async with (
            tenant_session(self._sessions, require_tenant_id()) as db,
            db.begin(),
        ):
            return await self._activity.prune_before(db, datetime.now(UTC) - older_than)

    # ── Approval requests ─────────────────────────────────────────────────────

    async def open_approval(
        self,
        agent_id: str,
        session_id: str,
        *,
        request_id: str,
        turn_id: str,
        kind: str,
        title: str,
        detail: str | None,
        options: list[ApprovalOption],
        questions: list[Question],
        room_id: str | None,
        thread_id: str | None,
        expires_at: datetime | None,
        approver_role: str | None = None,
        allowed_approver_ids: list[str] | None = None,
        exclude_requester: bool = False,
        requester_user_id: str | None = None,
    ) -> ApprovalRequest:
        """Open a request, or return it unchanged when the host retries the same open."""
        if kind not in APPROVAL_REQUEST_KINDS:
            raise SessionError("INVALID_EVENT", f"Unknown request kind: {kind}")
        if not title.strip():
            raise SessionError("INVALID_EVENT", "A request needs a title.")
        if len(title) > MAX_TITLE_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A request's title is at most {MAX_TITLE_CHARS} characters.",
            )
        if detail is not None and len(detail) > MAX_DETAIL_CHARS:
            raise SessionError(
                "INVALID_EVENT",
                f"A request's detail is at most {MAX_DETAIL_CHARS} characters.",
            )
        if kind == "approval":
            _check_approval_options(options, questions)
        else:
            _check_questions(options, questions)
        now = datetime.now(UTC)
        if expires_at is not None:
            if expires_at <= now:
                raise SessionError("INVALID_EVENT", "The request has already expired.")
            if expires_at - now > MAX_APPROVAL_LIFETIME:
                raise SessionError(
                    "INVALID_EVENT",
                    "A request may stay open for at most 24 hours.",
                )
        offered = [
            {
                "id": option.id,
                "label": _clip(option.label, _OPTION_LABEL_CHARS),
                "decision": option.decision,
            }
            for option in options
        ]
        asked = [_stored_question(question) for question in questions]
        tenant_id = require_tenant_id()
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            if room_id is not None:
                await self._require_member(db, agent_id, room_id)
            created = await self._approvals.insert_if_absent(
                db,
                ApprovalRequest(
                    agent_id=agent_id,
                    session_id=session_id,
                    request_id=request_id,
                    turn_id=turn_id,
                    kind=kind,
                    room_id=room_id,
                    thread_id=thread_id,
                    title=title,
                    detail=detail,
                    options=offered,
                    questions=asked,
                    state="open",
                    expires_at=expires_at,
                    approver_role=approver_role,
                    allowed_approver_ids=allowed_approver_ids,
                    exclude_requester=exclude_requester,
                    requester_user_id=requester_user_id,
                ),
            )
            row = await self._approvals.get(
                db, agent_id, session_id, request_id, for_update=False
            )
            assert row is not None
            if not created and (
                row.kind,
                row.turn_id,
                row.title,
                row.detail,
                row.options,
                row.questions,
                row.room_id,
                row.thread_id,
                row.expires_at,
                row.approver_role,
                row.allowed_approver_ids,
                row.exclude_requester,
                row.requester_user_id,
            ) != (
                kind,
                turn_id,
                title,
                detail,
                offered,
                asked,
                room_id,
                thread_id,
                expires_at,
                approver_role,
                allowed_approver_ids,
                exclude_requester,
                requester_user_id,
            ):
                raise SessionError(
                    "REQUEST_CONFLICT",
                    f"Request {request_id} of session {session_id} was already "
                    "opened with different content.",
                )
        if created:
            await report_approval_requested(
                self._telemetry,
                self._sessions,
                tenant_id=tenant_id,
                row=row,
                source=current_attribution().source,
            )
        return row

    async def answer_approval(
        self,
        agent_id: str,
        session_id: str,
        request_id: str,
        *,
        answer: RequestResult,
        answerer: Answerer,
    ) -> ApprovalRequest:
        """Record a person's answer. A repeat of the same answer by the same person is a no-op.

        The answerer must be someone who may address the agent: answering is
        talking to the agent, so it takes the same permission.
        """
        answered_by = answerer.recorded_as
        tenant_id = require_tenant_id()
        closed_as: str | None = None
        reviewer_error: SessionError | None = None
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            row = await self._require_request(db, agent_id, session_id, request_id)
            unfit: SessionError | None = None
            try:
                chosen, given = _answer_fields(row, answer)
            except SessionError as error:
                unfit = error
            if (
                unfit is None
                and row.state == "answered"
                and (row.answer, row.answers, row.answered_by)
                == (chosen, given, answered_by)
            ):
                return row
            await self._require_may_address(
                db, row.agent_id, row.room_id, answerer, doing="answer it"
            )
            expired_now = row.state == "open" and _past(row.expires_at)
            if expired_now:
                # Kept even though the answer is refused: the agent is owed the expiry.
                row.state = "expired"
            try:
                await self._require_reviewer_eligible(db, row, answerer)
            except SessionError as error:
                reviewer_error = error
            if reviewer_error is not None:
                pass
            elif row.state != "open":
                closed_as = row.state
            elif unfit is not None:
                raise unfit
            else:
                row.state = "answered"
                row.answer = chosen
                row.answers = given
                row.answered_by = answered_by
                row.answered_at = datetime.now(UTC)
        if expired_now:
            await self._report_expired(tenant_id, row)
        if reviewer_error is not None:
            raise reviewer_error
        if closed_as is not None:
            raise SessionError(
                "REQUEST_CLOSED", f"Request {request_id} is {closed_as}."
            )
        await report_approval_answered(
            self._telemetry,
            self._sessions,
            tenant_id=tenant_id,
            row=row,
            settled=_answered_by(answerer),
            linked_person=self._linked_person,
        )
        return row

    async def authorize_room_control(
        self, agent_id: str, room_id: str, person: PlatformPerson, *, doing: str
    ) -> None:
        """Refuse a person who may not address the agent in the room.

        A control drives the agent as surely as a message does, so it takes
        the same permission the room's own `!interrupt` is gated by.
        """
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            await self._require_may_address(db, agent_id, room_id, person, doing=doing)

    async def close_approval(
        self, agent_id: str, session_id: str, request_id: str
    ) -> ApprovalRequest:
        """The host no longer needs an answer. Closing a settled request changes nothing."""
        tenant_id = require_tenant_id()
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            row = await self._require_request(db, agent_id, session_id, request_id)
            closed = row.state == "open"
            if closed:
                row.state = "closed"
        if closed:
            # Taken back by the session: someone answered it in Switch
            # Console's own view of the session, or the turn moved on.
            await report_approval_answered(
                self._telemetry,
                self._sessions,
                tenant_id=tenant_id,
                row=row,
                settled=Settled(
                    answered_via="console_session",
                    source=current_attribution().source,
                    person=None,
                    platform_mxid=None,
                ),
                linked_person=None,
            )
        return row

    async def open_for_owner(self, owner_id: str) -> list[ApprovalRequest]:
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            return await self._approvals.open_for_owner(db, owner_id)

    async def undelivered_outcomes(self, agent_id: str) -> list[ApprovalRequest]:
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            return await self._approvals.undelivered(db, agent_id)

    async def mark_delivered(
        self, agent_id: str, session_id: str, request_id: str
    ) -> ApprovalRequest:
        async with (
            tenant_session(self._sessions, require_tenant_id()) as db,
            db.begin(),
        ):
            row = await self._require_request(db, agent_id, session_id, request_id)
            if row.state not in ("answered", "expired"):
                raise SessionError(
                    "REQUEST_OPEN",
                    f"Request {request_id} is {row.state}; there is no outcome to deliver.",
                )
            if row.delivered_at is None:
                row.delivered_at = datetime.now(UTC)
            return row

    async def end_orphaned_turns(self) -> list[tuple[str, str, str]]:
        """End the bound tenant's turns whose session is gone, and settle the
        subagents still running in it (`end_orphaned_turns` on the store). Run
        on a timer."""
        async with (
            tenant_session(self._sessions, require_tenant_id()) as db,
            db.begin(),
        ):
            return await self._activity.end_orphaned_turns(
                db,
                offline_quiet=ORPHANED_TURN_QUIET,
                session_quiet=ORPHANED_SESSION_QUIET,
                lease_ttl=LEASE_TTL,
                heartbeat_ttl=AgentSessionStore.ALWAYS_ON_TTL,
                text=ORPHANED_TURN_TEXT,
                subagent_text=ORPHANED_SUBAGENT_TEXT,
            )

    async def expire_due(self) -> list[ApprovalRequest]:
        """Expire the bound tenant's overdue requests. Run on a timer."""
        tenant_id = require_tenant_id()
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            expired = await self._approvals.expire_due(db, datetime.now(UTC))
        if is_reporting(self._telemetry):
            for row in expired:
                await self._report_expired(tenant_id, row)
        return expired

    async def _report_expired(self, tenant_id: str, row: ApprovalRequest) -> None:
        """Nobody answered in time: reported as the agent's owner's."""
        await report_approval_answered(
            self._telemetry,
            self._sessions,
            tenant_id=tenant_id,
            row=row,
            settled=Settled(
                answered_via="none", source="system", person=None, platform_mxid=None
            ),
            linked_person=None,
        )

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def _require_member(
        self, db: AsyncSession, agent_id: str, room_id: str
    ) -> None:
        found = await self._rooms.get_with_membership(db, room_id, agent_id)
        if found is None:
            raise SessionError("NOT_FOUND", f"Room not found: {room_id}")
        if not found[1]:
            raise SessionError("NOT_AUTHORIZED", "Agent is not a member of this room.")

    async def _require_may_address(
        self,
        db: AsyncSession,
        agent_id: str,
        room_id: str | None,
        answerer: Answerer,
        *,
        doing: str,
    ) -> None:
        agent = await db.get(Agent, agent_id)
        if agent is None:
            raise SessionError("NOT_FOUND", f"Agent not found: {agent_id}")
        if isinstance(answerer, SwitchUser):
            allowed = await self._switch_user_may_address(db, agent, room_id, answerer)
        elif room_id is not None:
            decision = await self._addressing.permitted(
                db, agent=agent, room_id=room_id, sender=answerer.mxid
            )
            allowed = decision.allowed
        else:
            # Asked outside any room, so no room's policy applies: only the
            # agent's owner may answer.
            principal = await self._addressing.resolve_sender(db, answerer.mxid)
            allowed = (
                principal is not None
                and agent.owner_id is not None
                and agent.owner_id in principal.user_ids
            )
        if not allowed:
            raise SessionError(
                "NOT_AUTHORIZED",
                f"You may not address this agent, so you may not {doing}.",
            )

    async def _require_reviewer_eligible(
        self,
        db: AsyncSession,
        row: ApprovalRequest,
        answerer: Answerer,
    ) -> None:
        """Enforce reviewer-role and non-self-approval constraints when set."""
        has_reviewer_scope = (
            row.approver_role is not None or row.allowed_approver_ids is not None
        )
        if not has_reviewer_scope and not row.exclude_requester:
            return

        if isinstance(answerer, SwitchUser):
            caller_user_ids = {answerer.user_id}
        else:
            principal = await self._addressing.resolve_sender(db, answerer.mxid)
            caller_user_ids = (
                set(principal.user_ids) if principal is not None else set()
            )

        if not caller_user_ids:
            raise SessionError(
                "NOT_AUTHORIZED",
                "Your chat account must be linked to a Switch user to answer a reviewer-scoped request.",
            )

        if (
            row.exclude_requester
            and row.requester_user_id is not None
            and row.requester_user_id in caller_user_ids
        ):
            raise SessionError(
                "NOT_AUTHORIZED",
                "You cannot approve your own request.",
            )

        if not has_reviewer_scope:
            return

        allowed = False
        if row.allowed_approver_ids is not None and bool(
            caller_user_ids & set(row.allowed_approver_ids)
        ):
            allowed = True
        if not allowed and row.approver_role is not None and row.room_id is not None:
            allowed = await RoomReviewerStore().has_role(
                db,
                room_id=row.room_id,
                role_name=row.approver_role,
                user_ids=caller_user_ids,
            )

        if not allowed:
            label = row.approver_role or "designated reviewers"
            raise SessionError(
                "NOT_AUTHORIZED",
                f"Only designated reviewers ({label}) may answer this request.",
            )

    async def _switch_user_may_address(
        self, db: AsyncSession, agent: Agent, room_id: str | None, user: SwitchUser
    ) -> bool:
        """The rule the platform follows when it speaks on a person's behalf."""
        if room_id is None:
            return agent.owner_id is not None and agent.owner_id == user.user_id
        room = await self._rooms.get(db, room_id)
        claimed = await self._external_users.get_by_user(db, user.user_id)
        return allows_on_behalf_of(
            parse_policy(agent.addressing_policy),
            room_id=room_id,
            group_id=room.group_id if room is not None else None,
            user_id=user.user_id,
            external_user_ids=[account.id for account in claimed],
            owner_user_id=agent.owner_id,
        )

    async def _linked_person(self, db: AsyncSession, mxid: str) -> str | None:
        """The Switch account a platform answerer's chat account is linked to,
        when exactly one person has confirmed it: their answer is reported as
        theirs, and the chat account with it, which Amplitude merges into that
        account for good, so a claim nobody confirmed never counts."""
        account = (
            await db.execute(
                select(ExternalUser.id)
                .join(Client, Client.id == ExternalUser.client_id)
                .where(Client.transport_user_id == mxid)
                .limit(1)
            )
        ).scalar_one_or_none()
        if account is None:
            return None
        claimants = await self._external_users.verified_claimant_ids(db, account)
        return claimants[0] if len(claimants) == 1 else None

    async def _require_request(
        self, db: AsyncSession, agent_id: str, session_id: str, request_id: str
    ) -> ApprovalRequest:
        row = await self._approvals.get(
            db, agent_id, session_id, request_id, for_update=True
        )
        if row is None:
            raise SessionError("NOT_FOUND", f"Request not found: {request_id}")
        return row


def _answered_by(answerer: Answerer) -> Settled:
    """Where an answer came from: a room's card for a platform person; a
    Switch Console chat or the web for a signed-in Switch user, by which of
    them sent the request."""
    if isinstance(answerer, PlatformPerson):
        return Settled(
            answered_via="room",
            source="messaging_app",
            person=None,
            platform_mxid=answerer.mxid,
        )
    source = current_attribution().source
    return Settled(
        answered_via="console_chat" if source == "console" else "web",
        source=source,
        person=answerer.user_id,
        platform_mxid=None,
    )


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _check_approval_options(
    options: list[ApprovalOption], questions: list[Question]
) -> None:
    if questions:
        raise SessionError("INVALID_EVENT", "An approval asks no questions.")
    ids = [option.id for option in options]
    if not options or len(options) > MAX_OPTIONS:
        raise SessionError(
            "INVALID_EVENT",
            f"An approval needs between 1 and {MAX_OPTIONS} options.",
        )
    if len(set(ids)) != len(ids) or not all(
        option.id and option.label and option.decision in DECISIONS
        for option in options
    ):
        raise SessionError(
            "INVALID_EVENT",
            "Options need distinct ids, non-empty labels and a known decision.",
        )


def _check_questions(options: list[ApprovalOption], questions: list[Question]) -> None:
    if options:
        raise SessionError(
            "INVALID_EVENT", "A questions request carries its options per question."
        )
    if not questions or len(questions) > MAX_QUESTIONS:
        raise SessionError(
            "INVALID_EVENT",
            f"A questions request needs between 1 and {MAX_QUESTIONS} questions.",
        )
    ids = [question.id for question in questions]
    if len(set(ids)) != len(ids) or not all(ids):
        raise SessionError("INVALID_EVENT", "Questions need distinct, non-empty ids.")
    for question in questions:
        option_ids = [option.id for option in question.options]
        if len(option_ids) > MAX_QUESTION_OPTIONS:
            raise SessionError(
                "INVALID_EVENT",
                f"A question offers at most {MAX_QUESTION_OPTIONS} options.",
            )
        if len(set(option_ids)) != len(option_ids) or not all(option_ids):
            raise SessionError(
                "INVALID_EVENT",
                f"The options of question {question.id} need distinct, non-empty ids.",
            )


def _stored_question(question: Question) -> dict[str, Any]:
    return {
        "id": question.id,
        "title": _clip(question.title, _QUESTION_TITLE_CHARS),
        "prompt": _clip(question.prompt, _QUESTION_PROMPT_CHARS),
        "options": [
            {
                "id": option.id,
                "label": _clip(option.label, _OPTION_LABEL_CHARS),
                "description": None
                if option.description is None
                else _clip(option.description, _OPTION_DESCRIPTION_CHARS),
            }
            for option in question.options
        ],
        "multi_select": question.multi_select,
        "allow_custom_answer": question.allow_custom_answer,
    }


def _answer_fields(
    row: ApprovalRequest, answer: RequestResult
) -> tuple[str | None, list[dict[str, Any]] | None]:
    """What an answer stores as: `answer` for an approval, `answers` for questions.

    Checked against the row: the option exists, or every question is answered
    once, with options it offered and words only where it takes them.
    """
    if row.kind == "approval":
        if not isinstance(answer, ApprovalResult):
            raise SessionError(
                "INVALID_ANSWER",
                "This request is an approval; pick one of its options.",
            )
        if answer.option_id not in {option["id"] for option in row.options}:
            raise SessionError(
                "INVALID_ANSWER",
                f"{answer.option_id!r} is not one of this request's options.",
            )
        return answer.option_id, None
    if not isinstance(answer, QuestionsResult):
        raise SessionError(
            "INVALID_ANSWER", "This request asks questions; answer each of them."
        )
    by_id = {entry.question_id: entry for entry in answer.answers}
    if len(by_id) != len(answer.answers):
        raise SessionError("INVALID_ANSWER", "A question was answered twice.")
    unknown = set(by_id) - {question["id"] for question in row.questions}
    if unknown:
        raise SessionError(
            "INVALID_ANSWER",
            f"{sorted(unknown)[0]!r} is not one of this request's questions.",
        )
    stored: list[dict[str, Any]] = []
    for position, question in enumerate(row.questions, start=1):
        entry = by_id.get(question["id"])
        if entry is None:
            raise SessionError(
                "INVALID_ANSWER",
                f"q{position} went unanswered, and every question needs an answer.",
            )
        offered = [option["id"] for option in question["options"]]
        picked = set(entry.selected_option_ids)
        if not picked <= set(offered):
            raise SessionError(
                "INVALID_ANSWER",
                f"q{position} was answered with an option it does not offer.",
            )
        if len(picked) > 1 and not question["multi_select"]:
            raise SessionError("INVALID_ANSWER", f"q{position} takes one option.")
        custom = entry.custom_text.strip() if entry.custom_text is not None else None
        if custom == "":
            custom = None
        if custom is not None:
            if not question["allow_custom_answer"]:
                raise SessionError(
                    "INVALID_ANSWER", f"q{position} does not take a written answer."
                )
            if len(custom) > MAX_CUSTOM_ANSWER_CHARS:
                raise SessionError(
                    "INVALID_ANSWER",
                    f"A written answer is at most {MAX_CUSTOM_ANSWER_CHARS} characters.",
                )
        if not picked and custom is None:
            raise SessionError("INVALID_ANSWER", f"q{position} was left empty.")
        stored.append(
            {
                "question_id": question["id"],
                "selected_option_ids": [o for o in offered if o in picked],
                "custom_text": custom,
            }
        )
    return None, stored


def _past(moment: datetime | None) -> bool:
    return moment is not None and moment <= datetime.now(UTC)


def _ended_background(
    before: list[dict[str, Any]] | None, after: list[dict[str, str]] | None
) -> set[str]:
    """The descriptions of the background work that ended between two reports
    of a turn: on the earlier list and not the later. A report that carries no
    list (None) says nothing about it, so nothing ended."""
    if before is None or after is None:
        return set()
    still = {task["task_id"] for task in after}
    return {task["description"] for task in before if task["task_id"] not in still}
