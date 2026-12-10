"""Puts session activity and requests on one bridge's platform.

Pushed, not scanned: `AgentSessionActivityListener` hands every change for the
bridge's tenant to `_on_change`, which only queues a key. A task of this
bridge's own drains the queue and does the platform work, so a slow or rate
limited platform never holds up the listener's other subscribers.

The queue has three lanes, drained most urgent first. A change just announced
is somebody waiting: a new turn's card and its 👀, a step. Retries, a resync's
catch-up and an agent going offline or coming back are owed but older. A
running turn's clock is cosmetic, so it waits behind both, and one the
platform refuses is dropped rather than retried: the next minute draws it.

A key queued while the same key is still waiting is dropped, and each key is
handled by reading the rows as they are now. So a burst of steps in one turn
costs one redraw rather than one per step, and a request answered before its
card was posted is posted already answered — or, if it is no longer open, not
at all.

**Requests** (approvals and questions). The card lives in
`approval_request_posts`: `token` rides in the controls and `handle` (`A<n>`)
is what a person types. The reservation is committed before the platform call,
with `external_post_id` null, so a process that dies mid-post leaves a card
marked unconfirmed rather than one posted twice; the card is then searched for
where the platform can be searched, and the channel told once where it cannot
and the platform may say so. An approval answered by a person is taken off a
platform that removes answered cards.

**Turns.** Each turn is drawn in one message, from its rows, with the adapter's
own activity rendering: every step, the stop control while it runs, and how
long it took. The asking message carries a queued or working marker while the
turn waits or runs — put on before the message is posted, so a platform short
of room for the message does not hold it back — and a platform that says a
turn is stuck in a message of its own gets one, cleared again once it no
longer applies. All of it sits in `turn_status_posts`.

Failures of a key are retried on a widening interval; a platform that asks for
a wait gets exactly that wait.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.attachments import ATTACHMENT_GROUP_KEY, parse_attachment_group
from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    ActivitySnapshot,
    AskedQuestion,
    MessagePartlySent,
    PlatformAdapter,
    RemovalFailed,
    RichContentFailed,
    RichContentFailedAfterPost,
    RichContentThrottled,
    RichContentWedged,
    ThreadUnavailable,
    TurnActivity,
    WorkEnding,
)
from switch_core.bridges.collaboration.session.renderers import (
    turn_state,
    work_ending,
)
from switch_core.bridges.collaboration.session.renderers.subagents import (
    is_tool_call,
    work_items,
)
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ApprovalRequest,
    ApprovalRequestPost,
    BridgeMessageMap,
    Message,
    Room,
    SteeredMessageMark,
    TurnStatusPost,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import (
    RoomStore,
    WorkThreadsMode,
    work_threads_mode_in,
)
from switch_core.db.stores.session_activity_post_store import (
    ApprovalRequestPostStore,
    SteeredMessageMarkStore,
    TurnStatusPostStore,
)
from switch_core.db.stores.session_activity_store import (
    TURN_ITEM_ID,
    AgentSessionActivityStore,
    ApprovalRequestStore,
)
from switch_core.delivery.addressing import AddressingResolver
from switch_core.session_activity.bridge_turns import (
    TurnView,
    status_state,
    turn_view,
)
from switch_core.session_activity.cards import (
    answerer_of,
    approval_card,
    approval_request,
)
from switch_core.session_activity.listener import AgentSessionActivityListener, Change
from switch_core.sessions.contract import DecidedBy, decided
from switch_core.sessions.presentation import (
    activity_error_summary,
    asker_account,
    notification_recipient,
    request_card_recipient,
)

logger = logging.getLogger(__name__)

HANDLE_PREFIX = "A"
_MINT_ATTEMPTS = 5
_HANDLE_CONSTRAINT = "uq_approval_request_posts_handle"
# An inbound message and the card answering it can race: the platform post a
# thread hangs off is mapped only once the inbound relay commits. Waited out a
# few times before the card goes to the channel root instead.
_THREAD_WAIT_SECONDS = 1.0
_THREAD_WAIT_ATTEMPTS = 5
# How far back a resync redraws settled cards and ended turns. A resync means
# announcements may have been lost; one lost a while ago has had its message
# corrected by a later resync already, and redrawing everything on each start
# would spend a platform's rate budget on messages nobody is looking at.
_RESYNC_WINDOW = timedelta(minutes=15)
# How often running turns are looked at again: for their agent going offline
# or coming back, and, where the platform redraws for it, for a clock that has
# moved on. Short against the shortest clock step (Discord's three seconds),
# so a redraw goes out close to when it is due rather than up to a tick late.
_TICK_SECONDS = 1.0
# How long after a platform closes a turn's message on its own the redraw that
# repairs it is due, so that the redraw finds it closed.
_AFTER_PLATFORM_CLOSE = timedelta(seconds=2)
# A redraw that is never due: a clock past the point where it earns one.
_NEVER = datetime.max.replace(tzinfo=UTC)
_RETRY_MIN_SECONDS = 5.0
_RETRY_MAX_SECONDS = 600.0
# How many refusals in a row a publication gets when the platform says such a
# refusal can clear on its own (a bot not yet in the channel, a post not yet
# visible). With the backoff above, five attempts span a little over a minute.
_MAX_REFUSALS = 5
# How many turns' drawn state one bridge remembers. Forgetting one costs a
# redraw nobody needed if that turn changes again, not a wrong one.
_MAX_REMEMBERED_TURNS = 4096
# A card that froze in the last hour is plausibly still on someone's screen and
# misleading them; under an older one a notice reaches nobody.
_WEDGE_NOTICE_MAX_AGE = timedelta(hours=1)
_WEDGE_NOTICE = (
    "⚠️ This platform dropped the live stream behind the message above, so that "
    "card is frozen and cannot be updated, finished, or removed. Whatever it is "
    "showing is the last thing the stream wrote, not where the turn got to — "
    "the turn itself was unaffected."
)
_HOST_OFFLINE = "The agent has gone offline, so this can't be answered until it's back."

Mark = Literal["queued", "working"]

# The queue's lanes, most urgent first; see the module docstring.
_NOW = 0
_SOON = 1
_CLOCK = 2


@dataclass(frozen=True)
class _WorkMessage:
    """A turn's work message (`!work-threads`) as posted, with what its
    ending needs should the turn be dropped before its row records it."""

    ref: str
    channel_id: str
    agent_name: str
    asked: AskedQuestion | None


@dataclass(frozen=True)
class _Target:
    channel_id: str
    thread_ref: str | None
    agent: Agent
    # The room's `!work-threads` setting. Whether a turn is actually drawn
    # that way also depends on where it was asked and on the platform.
    work_mode: WorkThreadsMode | None = None

    @property
    def agent_name(self) -> str:
        return self.agent.name


@dataclass(frozen=True)
class StopTarget:
    """What a Stop control on one of this bridge's messages would stop."""

    agent_id: str
    session_id: str
    room_id: str
    thread_id: str | None
    # The session's running turn now, which the pressed control must still name.
    running_turn_id: str | None
    # The turn the message shows. What Slack's own Stop on a session names,
    # which carries no turn of its own.
    turn_id: str | None = None
    # The thread the turn is drawn in on the platform, where an answer to the
    # press belongs; None at the channel root.
    thread_ref: str | None = None


@dataclass
class _TurnDrawn:
    """What this process last showed of a turn, so an unchanged redraw is skipped."""

    status_state: str | None = None
    attention_state: str | None = None
    status: str | None = None
    final: bool = False
    wedged: bool = False
    # When a running turn's message is next due a redraw without a change of
    # its own: its clock moving on, or the platform closing it.
    clock_due: datetime | None = None
    # When the platform closes the turn's message on its own, if it does.
    platform_closes_at: datetime | None = None
    # Whether the platform has been told the agent started, which happens once.
    nudged: bool = False
    # Whether the asking message carries how the turn ended, which is added once.
    ended_marked: bool = False


@dataclass
class _Backoff:
    """A key's waits between failed attempts: doubling, capped, cleared on
    success, and how many refusals in a row it has had."""

    waits: dict[tuple[str, ...], float] = field(default_factory=dict)
    refusals: dict[tuple[str, ...], int] = field(default_factory=dict)

    def next(self, key: tuple[str, ...]) -> float:
        wait = self.waits.get(key, _RETRY_MIN_SECONDS)
        self.waits[key] = min(wait * 2, _RETRY_MAX_SECONDS)
        return wait

    def refused(self, key: tuple[str, ...]) -> int:
        """Count one more refusal for `key`, and say how many it has had."""
        self.refusals[key] = self.refusals.get(key, 0) + 1
        return self.refusals[key]

    def clear(self, key: tuple[str, ...]) -> None:
        self.waits.pop(key, None)
        self.refusals.pop(key, None)


class _ThreadNotMappedYet(Exception):
    pass


_Key = tuple[str, ...]
_RESYNC: _Key = ("resync",)


class AgentSessionActivityPublisher:
    def __init__(
        self,
        *,
        adapter: PlatformAdapter,
        bridge_id: str,
        bridge_type: str,
        tenant_id: str,
        listener: AgentSessionActivityListener,
        session_factory: async_sessionmaker[AsyncSession],
        agent_online: Callable[[str], bool],
    ) -> None:
        self._adapter = adapter
        self._bridge_id = bridge_id
        self._bridge_type = bridge_type
        self._tenant_id = tenant_id
        self._listener = listener
        self._sessions = session_factory
        self._agent_online = agent_online
        self._approvals = ApprovalRequestStore()
        self._rooms = RoomStore()
        self._addressing = AddressingResolver(
            room_store=self._rooms,
            room_role_store=RoomRoleStore(),
            client_store=ClientStore(),
            agent_store=AgentStore(),
            external_user_store=ExternalUserStore(),
            # Only role mentions consult liveness; a permission check never does.
            live_connection_ids=set,
        )
        self._activity = AgentSessionActivityStore()
        self._card_posts = ApprovalRequestPostStore()
        self._turn_posts = TurnStatusPostStore()
        self._steered_marks_store = SteeredMessageMarkStore()
        self._lanes: tuple[deque[_Key], ...] = (deque(), deque(), deque())
        self._pending: dict[_Key, int] = {}
        self._wake = asyncio.Event()
        self._thread_waits: dict[_Key, int] = {}
        self._retries = _Backoff()
        self._drawn: OrderedDict[_Key, _TurnDrawn] = OrderedDict()
        self._live_turns: dict[_Key, str] = {}
        # A turn's row before its message is posted, holding the marker
        # already on the asking message until the row can be stored. Only in
        # memory: a restart in that window forgets the marker, and the turn
        # takes it off only if it is still running when the publisher is back.
        self._unposted: dict[_Key, TurnStatusPost] = {}
        # A turn's work message (`!work-threads`), from when it is posted until
        # the turn ends: the thread its activity is drawn in.
        self._work_messages: dict[_Key, _WorkMessage] = {}
        # Turns whose work message may be left saying "Working on…": the
        # turn was dropped or stopped being published here before its ending
        # ran. Settled after the publication that found them (`_handle`).
        self._orphaned_work: dict[_Key, _WorkMessage | None] = {}
        # What each turn drawn away from its question (`!work-threads`)
        # answers, read once per turn so its redraws can point back. Bounded
        # rather than emptied when a turn ends, since an ended turn can still
        # be redrawn; the oldest go first.
        self._asked: OrderedDict[_Key, AskedQuestion] = OrderedDict()
        self._open_cards: dict[_Key, str] = {}
        self._online_seen: dict[str, bool] = {}
        self._unsure_marks: set[_Key] = set()
        self._card_edit_failures: dict[str, tuple[str, str | None]] = {}
        self._noted_unconfirmed: set[str] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._unsubscribe: Callable[[], None] | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._tasks:
            raise RuntimeError("AgentSessionActivityPublisher is already started")
        self._unsubscribe = self._listener.subscribe(
            self._tenant_id, self._on_change, self._on_resync
        )
        self._tasks = [
            asyncio.create_task(
                self._run(), name=f"session-activity-bridge-{self._bridge_id}"
            ),
            asyncio.create_task(
                self._tick_forever(),
                name=f"session-activity-bridge-tick-{self._bridge_id}",
            ),
        ]
        # The listener resyncs its subscribers when it connects, which may have
        # happened before this bridge started. The resync itself only reads and
        # queues, so it goes first and what it finds owed waits its turn.
        self._enqueue(_RESYNC, _NOW)

    async def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        # A task that had already died is logged rather than raised: the
        # bridge stopping this publisher goes on to close its platform
        # connection, and a second stop has nothing left to raise.
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for task, result in zip(tasks, results, strict=True):
            if isinstance(result, Exception):
                logger.error(
                    "Session activity task %s had stopped on an error",
                    task.get_name(),
                    exc_info=result,
                )

    # ── Listener callbacks: queue only ────────────────────────────────────────

    async def _on_change(self, change: Change) -> None:
        if change.kind.startswith("approval."):
            self._enqueue(
                ("approval", change.agent_id, change.session_id, change.key), _NOW
            )
        elif change.kind == "activity":
            self._enqueue(
                ("turn", change.agent_id, change.session_id, change.key), _NOW
            )

    async def _on_resync(self) -> None:
        self._enqueue(_RESYNC, _NOW)

    def _enqueue(self, key: _Key, lane: int) -> None:
        """Queue a key in a lane, or move it up to one if it waits in a lower one."""
        queued = self._pending.get(key)
        if queued is not None and queued <= lane:
            return
        self._pending[key] = lane
        self._lanes[lane].append(key)
        self._wake.set()

    def _enqueue_later(self, key: _Key, delay: float, lane: int) -> None:
        asyncio.get_running_loop().call_later(delay, self._enqueue, key, lane)

    def _retry_later(self, key: _Key) -> None:
        self._enqueue_later(key, self._retries.next(key), _SOON)

    def _give_up_on(self, key: _Key, error: Exception) -> str | None:
        """Why a failed publication is not worth another attempt, or None to
        try it again.

        A refusal the platform calls permanent is given up on at once, and a
        bounded one after `_MAX_REFUSALS` of them in a row; a transient
        failure is always tried again.
        """
        kind = self._adapter.classify_refusal(error)
        if kind == "transient":
            return None
        if kind == "bounded":
            refusals = self._retries.refused(key)
            if refusals < _MAX_REFUSALS:
                return None
            reason = f"refused it {refusals} times in a row"
        else:
            reason = "refused it, and sending it again would be refused again"
        self._retries.clear(key)
        return f"{self._adapter.platform_name} {reason}"

    def _retry_ended_turn(
        self, key: _Key, error: RichContentFailed, ended: bool
    ) -> str:
        """Try an ended turn's refused message again after a wait, unless it is
        not worth another attempt. Says which, for the log line reporting the
        refusal."""
        if not ended:
            return "The next change to the turn tries again."
        reason = self._give_up_on(key, error)
        if reason is not None:
            self._orphaned_work[key] = self._work_messages.pop(key, None)
            return f"The turn has ended and {reason}; dropping it."
        self._retry_later(key)
        return "The turn has ended; trying again after a wait."

    async def _next(self) -> tuple[_Key, int]:
        """The first key in the most urgent lane holding one, and that lane.

        A key moved up a lane leaves its old entry behind, which is passed over
        here because the key is no longer pending in that lane.
        """
        while True:
            for lane, queue in enumerate(self._lanes):
                while queue:
                    key = queue.popleft()
                    if self._pending.get(key) == lane:
                        del self._pending[key]
                        return key, lane
            self._wake.clear()
            await self._wake.wait()

    # ── The bridge's own tasks ────────────────────────────────────────────────

    async def _run(self) -> None:
        while True:
            key, lane = await self._next()
            try:
                await self._handle(key)
            except asyncio.CancelledError:
                raise
            except RichContentThrottled as throttled:
                if lane == _CLOCK:
                    continue
                # Routine under load: the cooldown logs the workspace-wide hold.
                logger.debug(
                    "%s asked bridge %s to wait %.1fs; retrying %s then.",
                    self._adapter.platform_name,
                    self._bridge_id,
                    throttled.retry_after,
                    key,
                )
                self._enqueue_later(key, throttled.retry_after, _SOON)
            except _ThreadNotMappedYet:
                self._enqueue_later(key, _THREAD_WAIT_SECONDS, lane)
            except Exception as error:
                reason = self._give_up_on(key, error)
                if reason is not None:
                    logger.error(
                        "Could not publish %s on bridge %s, and %s; dropping it: %s",
                        key,
                        self._bridge_id,
                        reason,
                        error,
                        exc_info=error,
                    )
                    if key[0] == "turn":
                        self._orphaned_work[key] = self._work_messages.pop(key, None)
                        await self._settle_orphaned_work()
                    continue
                # The delivery loop: one key failing must not stop the rest.
                delay = self._retries.next(key)
                logger.exception(
                    "Could not publish %s on bridge %s; trying again in %.0fs.",
                    key,
                    self._bridge_id,
                    delay,
                )
                self._enqueue_later(key, delay, _SOON)

    async def _tick_forever(self) -> None:
        while True:
            await asyncio.sleep(_TICK_SECONDS)
            self._tick(datetime.now(UTC))

    def _tick(self, now: datetime) -> None:
        """Queue what moved without a change of its own: an agent going offline
        or coming back, and a running turn's clock once it shows another minute.

        No clock while the platform is holding edits back. Each redraw would
        only be refused, and the first tick after the wait draws whichever
        clocks are due by then.
        """
        clock = (
            self._adapter.redraws_for_elapsed_time
            and self._adapter.rich_updates_held_for() <= 0
        )
        for keys in (self._live_turns, self._open_cards):
            for key, agent_id in list(keys.items()):
                online = self._agent_online(agent_id)
                if self._online_seen.get(agent_id) != online:
                    self._enqueue(key, _SOON)
                elif (
                    clock
                    and online
                    and keys is self._live_turns
                    and self._clock_due(key, now)
                ):
                    self._enqueue(key, _CLOCK)

    def _clock_due(self, key: _Key, now: datetime) -> bool:
        drawn = self._drawn.get(key)
        return drawn is None or drawn.clock_due is None or drawn.clock_due <= now

    async def _handle(self, key: _Key) -> None:
        kind = key[0]
        if kind == "resync":
            await self._resync()
        elif kind == "approval":
            await self._publish_approval(key, key[1], key[2], key[3])
        elif kind == "turn":
            try:
                await self._publish_turn(key, key[1], key[2], key[3])
            finally:
                await self._settle_orphaned_work()
        else:
            raise ValueError(f"Unknown publication key {key!r}")

    async def _resync(self) -> None:
        since = datetime.now(UTC) - _RESYNC_WINDOW
        async with tenant_session(self._sessions, self._tenant_id) as db:
            posted = exists().where(
                ApprovalRequestPost.bridge_id == self._bridge_id,
                ApprovalRequestPost.agent_id == ApprovalRequest.agent_id,
                ApprovalRequestPost.session_id == ApprovalRequest.session_id,
                ApprovalRequestPost.request_id == ApprovalRequest.request_id,
            )
            requests = (
                await db.execute(
                    select(
                        ApprovalRequest.agent_id,
                        ApprovalRequest.session_id,
                        ApprovalRequest.request_id,
                    )
                    .join(Room, Room.id == ApprovalRequest.room_id)
                    .where(
                        Room.bridge_id == self._bridge_id,
                        or_(
                            ApprovalRequest.state == "open",
                            and_(ApprovalRequest.updated_at >= since, posted),
                        ),
                    )
                )
            ).all()
            unended = and_(
                AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                AgentSessionActivityItem.status.in_(("queued", "running")),
            )
            turns = (
                await db.execute(
                    select(
                        AgentSessionActivityItem.agent_id,
                        AgentSessionActivityItem.session_id,
                        AgentSessionActivityItem.turn_id,
                        func.max(AgentSessionActivityItem.updated_at),
                        func.bool_or(unended),
                        TurnStatusPost.updated_at,
                    )
                    .join(Room, Room.id == AgentSessionActivityItem.room_id)
                    .outerjoin(
                        TurnStatusPost,
                        and_(
                            TurnStatusPost.bridge_id == self._bridge_id,
                            TurnStatusPost.agent_id
                            == AgentSessionActivityItem.agent_id,
                            TurnStatusPost.session_id
                            == AgentSessionActivityItem.session_id,
                            TurnStatusPost.turn_id == AgentSessionActivityItem.turn_id,
                        ),
                    )
                    .where(
                        Room.bridge_id == self._bridge_id,
                        or_(AgentSessionActivityItem.updated_at >= since, unended),
                    )
                    .group_by(
                        AgentSessionActivityItem.agent_id,
                        AgentSessionActivityItem.session_id,
                        AgentSessionActivityItem.turn_id,
                        TurnStatusPost.updated_at,
                    )
                )
            ).all()
            marked = await self._turn_posts.marked(db, self._bridge_id)
            steered = await self._steered_marks_store.marked(db, self._bridge_id)
            # A work thread whose turn's ending had not run: it is owed the
            # plan under its answer, or the line the turn ended on.
            unfinished = (
                await db.execute(
                    select(
                        TurnStatusPost.agent_id,
                        TurnStatusPost.session_id,
                        TurnStatusPost.turn_id,
                    ).where(
                        TurnStatusPost.bridge_id == self._bridge_id,
                        TurnStatusPost.work_message_ref.is_not(None),
                        TurnStatusPost.work_finished_at.is_(None),
                    )
                )
            ).all()
        for agent_id, session_id, request_id in requests:
            self._enqueue(("approval", agent_id, session_id, request_id), _SOON)
        for agent_id, session_id, turn_id, changed, running, drawn_at in turns:
            # An ended turn whose message was last drawn after its last change
            # already shows how it ended.
            if running or drawn_at is None or drawn_at < changed:
                self._enqueue(("turn", agent_id, session_id, turn_id), _SOON)
        for post in marked:
            self._enqueue(("turn", post.agent_id, post.session_id, post.turn_id), _SOON)
        for mark in steered:
            self._enqueue(("turn", mark.agent_id, mark.session_id, mark.turn_id), _SOON)
        for agent_id, session_id, turn_id in unfinished:
            self._enqueue(("turn", agent_id, session_id, turn_id), _SOON)

    # ── Where a room's publications go ────────────────────────────────────────

    async def _target(
        self,
        db: AsyncSession,
        key: _Key,
        agent_id: str,
        room_id: str,
        thread_id: str | None,
    ) -> _Target | None:
        """The channel and thread for a room on this bridge, or None if it is not on it."""
        found = await self._rooms.get_with_membership(db, room_id, agent_id)
        if found is None or found[0].bridge_id != self._bridge_id:
            return None
        room, member = found
        if not room.external_channel_id:
            logger.warning(
                "Room %s is on bridge %s but has no channel; nothing is published there.",
                room_id,
                self._bridge_id,
            )
            return None
        agent = await db.get(Agent, agent_id)
        if agent is None:
            return None
        if not member:
            logger.warning(
                "Not publishing for agent %s in room %s: it is no longer a member.",
                agent.name,
                room_id,
            )
            return None
        return _Target(
            channel_id=room.external_channel_id,
            thread_ref=await self._thread_ref(
                db, key, room.external_channel_id, thread_id
            ),
            agent=agent,
            work_mode=work_threads_mode_in(room.metadata_),
        )

    async def _platform_ref(
        self, db: AsyncSession, channel_id: str, switch_id: str | None
    ) -> str | None:
        """The platform's post for a Switch message in this channel, if it has one."""
        if switch_id is None:
            return None
        external_post_id: str | None = await db.scalar(
            select(BridgeMessageMap.external_post_id).where(
                BridgeMessageMap.bridge_id == self._bridge_id,
                BridgeMessageMap.external_channel_id == channel_id,
                BridgeMessageMap.transport_event_id == switch_id,
            )
        )
        return external_post_id

    async def _thread_ref(
        self, db: AsyncSession, key: _Key, channel_id: str, thread_id: str | None
    ) -> str | None:
        if thread_id is None:
            return None
        external_post_id = await self._platform_ref(db, channel_id, thread_id)
        if external_post_id is not None:
            self._thread_waits.pop(key, None)
            return external_post_id
        waited = self._thread_waits.get(key, 0)
        if waited < _THREAD_WAIT_ATTEMPTS:
            self._thread_waits[key] = waited + 1
            raise _ThreadNotMappedYet(thread_id)
        self._thread_waits.pop(key, None)
        logger.warning(
            "Switch message %s has no post in channel %s on bridge %s; "
            "publishing %s at the channel root instead of in its thread.",
            thread_id,
            channel_id,
            self._bridge_id,
            key,
        )
        return None

    async def _recipient(
        self,
        db: AsyncSession,
        room_id: str,
        agent: Agent,
        turn_row: AgentSessionActivityItem | None,
        thread_ref: str | None,
    ) -> str | None:
        """Who a post asking someone to act names: whoever asked, else the owner."""
        return await notification_recipient(
            db,
            bridge_id=self._bridge_id,
            room_id=room_id,
            surface=self._bridge_type,
            actor_id=await self._asker(db, turn_row),
            agent=agent,
            thread_id=thread_ref,
        )

    async def _card_recipient(
        self,
        db: AsyncSession,
        room_id: str,
        agent: Agent,
        turn_row: AgentSessionActivityItem | None,
        thread_ref: str | None,
    ) -> str | None:
        """Who a new request card names: in a thread, somebody who may answer it."""
        if thread_ref is None:
            return await self._recipient(db, room_id, agent, turn_row, None)

        async def may_answer(sender: str) -> bool:
            decision = await self._addressing.permitted(
                db, agent=agent, room_id=room_id, sender=sender
            )
            return decision.allowed

        return await request_card_recipient(
            db,
            bridge_id=self._bridge_id,
            room_id=room_id,
            actor_id=await self._asker(db, turn_row),
            agent=agent,
            may_answer=may_answer,
        )

    async def _asker(
        self, db: AsyncSession, turn_row: AgentSessionActivityItem | None
    ) -> str | None:
        """The room identity of whoever sent the message a turn answers, if known."""
        if turn_row is None or turn_row.message_id is None:
            return None
        sender: str | None = await db.scalar(
            select(Message.sender_id).where(
                Message.transport_event_id == turn_row.message_id
            )
        )
        return sender

    async def _turn_row(
        self, db: AsyncSession, agent_id: str, session_id: str, turn_id: str
    ) -> AgentSessionActivityItem | None:
        return await db.get(
            AgentSessionActivityItem,
            (self._tenant_id, agent_id, session_id, turn_id, TURN_ITEM_ID),
        )

    # ── Request cards ─────────────────────────────────────────────────────────

    async def _publish_approval(
        self, key: _Key, agent_id: str, session_id: str, request_id: str
    ) -> None:
        async with tenant_session(self._sessions, self._tenant_id) as db:
            row = await self._approvals.get(
                db, agent_id, session_id, request_id, for_update=False
            )
            if row is None or row.room_id is None:
                self._open_cards.pop(key, None)
                return
            post = await self._card_posts.get(
                db, self._bridge_id, agent_id, session_id, request_id, for_update=False
            )
            if (post is None and row.state != "open") or (
                post is not None and post.removed_at is not None
            ):
                self._open_cards.pop(key, None)
                return
            target = await self._target(db, key, agent_id, row.room_id, row.thread_id)
            if target is None:
                self._open_cards.pop(key, None)
                return
            decided_by, responder = await answerer_of(db, row, self._bridge_id)
            turn_row = await self._turn_row(db, agent_id, session_id, row.turn_id)
            if (
                post is None
                and _known_root_turn(turn_row)
                and (
                    not self._adapter.broadcasts_thread_replies
                    # The turn's work is in a thread nobody follows. A card
                    # there would mention the asker, and a mention makes them
                    # follow it, so the turn ending would mark it unread for
                    # them after all: it goes where the question was, as the
                    # answer does.
                    or await self._work_mode(target) is not None
                )
            ):
                # Asked in the channel, and this platform cannot show a
                # threaded card there as well: the card belongs where the
                # question was, not in a thread whose answers are the only
                # ones it would hear.
                target = replace(target, thread_ref=None)
            online = self._agent_online(agent_id)
            asking = post is None and row.state == "open"
            recipient = (
                await self._card_recipient(
                    db, row.room_id, target.agent, turn_row, target.thread_ref
                )
                if asking
                else None
            )
            db.expunge_all()
        self._online_seen[agent_id] = online
        if row.state == "open":
            self._open_cards[key] = agent_id
        else:
            self._open_cards.pop(key, None)
        # The turn's status says what it is held up on, which this request
        # just opened or settled.
        self._enqueue(("turn", agent_id, session_id, row.turn_id), _SOON)
        unavailable = _HOST_OFFLINE if not online and row.state == "open" else None
        if post is None:
            await self._post_card(
                row,
                target,
                asked_at_root=_asked_at_root(turn_row),
                broadcast=_known_root_turn(turn_row),
                unavailable_reason=unavailable,
                notify_external_id=recipient,
                notify_unreachable=recipient is None
                and self._adapter.notifies_only_by_mention,
            )
            self._retries.clear(key)
            return
        if post.external_post_id is None:
            recovered = await self._unconfirmed(key, post)
            if recovered is None:
                return
            post = recovered
        if getattr(self._adapter, "removes_answered_cards", False) and decided(
            approval_request(row, decided_by)
        ):
            if await self._remove_card(key, post):
                return
        await self._refresh_card(
            row,
            post,
            target,
            decided_by=decided_by,
            responder=responder,
            unavailable_reason=unavailable,
        )
        self._retries.clear(key)

    async def _post_card(
        self,
        row: ApprovalRequest,
        target: _Target,
        *,
        asked_at_root: bool,
        broadcast: bool,
        unavailable_reason: str | None,
        notify_external_id: str | None,
        notify_unreachable: bool,
    ) -> None:
        post = await self._reserve(row, target)
        if post is None:
            return
        card = approval_card(
            row,
            post,
            decided_by=None,
            responder_external_id=None,
            unavailable_reason=unavailable_reason,
            notify_external_id=notify_external_id,
            notify_unreachable=notify_unreachable,
        )
        card = replace(card, asked_at_root=broadcast)
        thread_ref = target.thread_ref
        try:
            try:
                ref = await self._adapter.post_rich(
                    target.channel_id, target.agent_name, card, thread_ref
                )
            except ThreadUnavailable as missing:
                if not asked_at_root:
                    # Asked in a thread the platform no longer has: the channel
                    # root is people who were never in that conversation.
                    raise
                logger.warning(
                    "No thread for request %s in channel %s (%s); posting its "
                    "card at the channel root, where it was asked.",
                    row.request_id,
                    target.channel_id,
                    missing,
                )
                thread_ref = None
                ref = await self._adapter.post_rich(
                    target.channel_id, target.agent_name, card, None
                )
        except RichContentFailed:
            await self._release(post)
            raise
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._card_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.request_id,
                for_update=True,
            )
            if stored is None:
                logger.error(
                    "Posted card %s for request %s in channel %s, but its "
                    "reservation is gone, so the card answers nothing.",
                    post.handle,
                    post.request_id,
                    target.channel_id,
                )
                return
            stored.external_post_id = ref
            stored.thread_ref = thread_ref
        logger.info(
            "Posted card %s for request %s of session %s in channel %s",
            post.handle,
            row.request_id,
            row.session_id,
            target.channel_id,
        )

    async def _refresh_card(
        self,
        row: ApprovalRequest,
        post: ApprovalRequestPost,
        target: _Target,
        *,
        decided_by: DecidedBy | None,
        responder: str | None,
        unavailable_reason: str | None,
    ) -> None:
        """Redraw a card; a redraw that fails says so under the card, once per state.

        A stale card goes on offering buttons for a request that has settled,
        and a reader cannot tell that pressing one will do nothing.
        """
        assert post.external_post_id is not None
        card = approval_card(
            row,
            post,
            decided_by=decided_by,
            responder_external_id=responder,
            unavailable_reason=unavailable_reason,
            notify_external_id=None,
            notify_unreachable=False,
        )
        try:
            await self._adapter.update_rich(
                post.external_channel_id,
                target.agent_name,
                post.external_post_id,
                card,
                post.thread_ref,
            )
        except RichContentThrottled:
            raise
        except RichContentFailed as error:
            logger.error(
                "Could not update the card for request %s in channel %s: %s. "
                "Posting the outcome as a reply instead.",
                post.request_id,
                post.external_channel_id,
                error,
            )
            state = (row.state, unavailable_reason)
            if self._card_edit_failures.get(post.token) != state:
                try:
                    await self._adapter.admin_message(
                        post.external_channel_id,
                        f"The card for request {post.handle} above could not be "
                        "updated, so it may still be offering buttons that no "
                        "longer work.",
                        self._adapter.notice_address(
                            post.external_post_id, post.thread_ref
                        ),
                        drawn=error.text,
                    )
                except MessagePartlySent as partial:
                    # Part of it is in the channel, with a line saying the rest
                    # is missing; posting it again would repeat that part.
                    logger.error(
                        "The notice that the card for request %s could not be "
                        "updated reached channel %s only in part: %s",
                        post.request_id,
                        post.external_channel_id,
                        partial,
                    )
                self._card_edit_failures[post.token] = state
            raise
        self._card_edit_failures.pop(post.token, None)

    async def _remove_card(self, key: _Key, post: ApprovalRequestPost) -> bool:
        """Take an answered card off the platform. True once it is gone.

        Nothing is written until the platform says the card is gone; a
        deletion whose acknowledgement was lost is settled by asking again,
        which the platform answers as already gone. A refusal leaves the card
        settled and readable, and is tried again later.
        """
        assert post.external_post_id is not None
        try:
            await self._adapter.remove_publication(
                post.external_channel_id, post.external_post_id
            )
        except RichContentThrottled:
            raise
        except RemovalFailed as refusal:
            delay = self._retries.next(key)
            logger.warning(
                "Card %s for request %s was answered but %s would not take it "
                "back: %s. It stays in channel %s showing the decision; trying "
                "again in %.0fs.",
                post.handle,
                post.request_id,
                self._adapter.platform_name,
                refusal,
                post.external_channel_id,
                delay,
            )
            self._enqueue_later(key, delay, _SOON)
            return False
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._card_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.request_id,
                for_update=True,
            )
            if stored is not None and stored.removed_at is None:
                stored.removed_at = datetime.now(UTC)
        self._retries.clear(key)
        return True

    async def _reserve(
        self, row: ApprovalRequest, target: _Target
    ) -> ApprovalRequestPost | None:
        """Hold a handle nobody else in the channel has. None if another poster got there first."""
        token = secrets.token_urlsafe(16)
        async with tenant_session(self._sessions, self._tenant_id) as db:
            start = await self._card_posts.count_in_channel(
                db, self._bridge_id, target.channel_id
            )
            for attempt in range(_MINT_ATTEMPTS):
                post = ApprovalRequestPost(
                    tenant_id=self._tenant_id,
                    bridge_id=self._bridge_id,
                    agent_id=row.agent_id,
                    session_id=row.session_id,
                    request_id=row.request_id,
                    token=token,
                    handle=f"{HANDLE_PREFIX}{start + 1 + attempt}",
                    external_channel_id=target.channel_id,
                    external_post_id=None,
                    thread_ref=target.thread_ref,
                )
                try:
                    async with db.begin_nested():
                        await self._card_posts.create(db, post)
                except IntegrityError as error:
                    if _HANDLE_CONSTRAINT in str(error.orig):
                        continue
                    existing = await self._card_posts.get(
                        db,
                        self._bridge_id,
                        row.agent_id,
                        row.session_id,
                        row.request_id,
                        for_update=False,
                    )
                    if existing is None:
                        raise
                    return None
                await db.commit()
                return post
        raise RuntimeError(
            f"No free handle for request {row.request_id} in channel "
            f"{target.channel_id} after {_MINT_ATTEMPTS} tries; it has no card, "
            "because a card nobody can name cannot be answered by typing."
        )

    async def _release(self, post: ApprovalRequestPost) -> None:
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._card_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.request_id,
                for_update=True,
            )
            if stored is not None and stored.external_post_id is None:
                await db.delete(stored)

    async def _unconfirmed(
        self, key: _Key, post: ApprovalRequestPost
    ) -> ApprovalRequestPost | None:
        """A card whose post was never confirmed: find it, or say so; never repost."""
        if post.unconfirmed_notice_at is not None:
            return None
        if not self._adapter.recovers_uncertain_posts:
            if self._adapter.discloses_unconfirmed_posts:
                await self._disclose_unconfirmed(post)
            elif post.token not in self._noted_unconfirmed:
                self._noted_unconfirmed.add(post.token)
                logger.error(
                    "Delivery of card %s in channel %s was never confirmed, and "
                    "%s can neither search for it nor say so in the channel. The "
                    "reservation is held and request %s can still be answered in "
                    "Console.",
                    post.handle,
                    post.external_channel_id,
                    self._adapter.platform_name,
                    post.request_id,
                )
            return None
        ref = await self._adapter.find_request_card(
            post.external_channel_id,
            post.thread_ref,
            post.token,
            post.created_at,
            post.handle,
        )
        if ref is None:
            delay = self._retries.next(key)
            logger.warning(
                "Card %s for request %s in channel %s was never confirmed and is "
                "not on %s yet. It is not posted again, to avoid asking twice; "
                "looking again in %.0fs.",
                post.handle,
                post.request_id,
                post.external_channel_id,
                self._adapter.platform_name,
                delay,
            )
            self._enqueue_later(key, delay, _SOON)
            return None
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._card_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.request_id,
                for_update=True,
            )
            if stored is None:
                return None
            stored.external_post_id = ref
        post.external_post_id = ref
        return post

    async def _disclose_unconfirmed(self, post: ApprovalRequestPost) -> None:
        """Say once in the channel that this card cannot be answered there.

        The row is stamped before the message is sent: a second notice would
        say nothing the first did not, so losing the notice to a crash
        mid-send is the cheaper mistake.
        """
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._card_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.request_id,
                for_update=True,
            )
            if stored is None or stored.unconfirmed_notice_at is not None:
                return
            stored.unconfirmed_notice_at = datetime.now(UTC)
        sent = await self._adapter.admin_message(
            post.external_channel_id,
            f"Switch could not confirm that request **{post.handle}** reached "
            "this chat. If a card for it is here, answering it here will not "
            "work — answer it in Switch Console instead.",
            post.thread_ref,
        )
        if sent is None:
            logger.error(
                "Could not tell channel %s that card %s was never confirmed. The "
                "request can still be answered in Console, but nothing in the "
                "channel says so, and this is not attempted again.",
                post.external_channel_id,
                post.handle,
            )

    # ── Turns ─────────────────────────────────────────────────────────────────

    async def _publish_turn(
        self, key: _Key, agent_id: str, session_id: str, turn_id: str
    ) -> None:
        async with tenant_session(self._sessions, self._tenant_id) as db:
            view = turn_view(
                await self._activity.turn(db, agent_id, session_id, turn_id)
            )
            if view is None or view.row.room_id is None:
                self._forget_turn(key)
                return
            room_id = view.row.room_id
            target = await self._target(db, key, agent_id, room_id, view.row.thread_id)
            if target is None:
                self._forget_turn(key)
                return
            asked_on = (
                await self._platform_ref(db, target.channel_id, view.row.message_id)
                or target.thread_ref
            )
            if not self._adapter.threads_answers_to_root_messages and _known_root_turn(
                view.row
            ):
                # Asked in the channel, on a platform where a thread under the
                # message would be a new conversation: the turn stays beside it.
                target = replace(target, thread_ref=None)
            asked = (
                await self._asked_question(
                    db,
                    key,
                    view,
                    target.channel_id,
                    asked_on,
                    target.thread_ref if _known_thread_turn(view.row) else None,
                )
                if target.work_mode is not None
                and await self._adapter.hosts_work_threads(target.channel_id)
                else None
            )
            steered_refs = {
                message_id: await self._platform_ref(db, target.channel_id, message_id)
                for message_id in view.steered_messages
            }
            steered_marks = await self._steered_marks_store.of_turn(
                db, self._bridge_id, agent_id, session_id, turn_id
            )
            post = await self._turn_posts.get(
                db, self._bridge_id, agent_id, session_id, turn_id, for_update=False
            )
            now: datetime = (await db.execute(select(func.now()))).scalar_one()
            unended = [
                row.turn_id
                for row in await self._activity.turns_of_session(
                    db, agent_id, session_id
                )
                if row.status in ("queued", "running") and row.turn_id != turn_id
            ]
            running = await self._running_turn(db, agent_id, session_id)
            open_kinds = (
                set()
                if view.ended
                else await self._approvals.open_kinds_for_turn(
                    db, agent_id, session_id, turn_id
                )
            )
            online = self._agent_online(agent_id)
            error_summary = activity_error_summary(view.turn, online=online)
            recipient = (
                await self._recipient(
                    db, room_id, target.agent, view.row, target.thread_ref
                )
                if error_summary and self._adapter.separate_attention_slot
                else None
            )
            # Who the turn answers, for a live message addressed to someone and
            # a work thread's agent session. Only a first publication opens
            # either, so only that asks. The asker alone, never the agent's
            # owner in their place: a stream or a session for someone who did
            # not ask is addressed to the wrong person.
            # A work thread's turn asks on every draw: its stream can be
            # replaced by a new one, which needs someone to address it to.
            answering = (
                await asker_account(
                    db,
                    bridge_id=self._bridge_id,
                    room_id=room_id,
                    actor_id=await self._asker(db, view.row),
                )
                if post is None or (post.work_message_ref and not _inline(post))
                else None
            )
            db.expunge_all()
        self._online_seen[agent_id] = online
        interrupt_turn_id = None if view.ended else running
        elapsed = view.elapsed_seconds(now)
        drawn = self._remembered(key)
        was_final = drawn.final
        awaiting: Literal["approval", "answer"] | None = (
            "approval"
            if "approval" in open_kinds
            else "answer"
            if "questions" in open_kinds
            else None
        )
        content = TurnActivity(
            view.items,
            view.turn,
            elapsed,
            interrupt_turn_id=interrupt_turn_id,
            recipient_external_id=answering,
            work_thread=post is not None
            and post.work_message_ref is not None
            and not _inline(post),
            has_session=post is not None and post.work_message_ref is not None,
            stopped_by=post.stopped_by if post is not None else None,
            asked=asked,
            awaiting=awaiting,
        )
        if post is not None and _inline(post):
            # Switch's own room tools are talking, not work: an inline status
            # message leaves them out of its plan and its count.
            content = replace(content, items=work_items(content.items))
        state = status_state(
            view,
            elapsed_seconds=elapsed,
            interrupt_turn_id=interrupt_turn_id,
            clock_redraws=self._adapter.redraws_for_elapsed_time,
            clock_seconds=self._adapter.clock_redraw_seconds,
            clock_until=self._adapter.clock_redraws_for_seconds,
            closed_by_platform=drawn.platform_closes_at is not None
            and drawn.platform_closes_at <= datetime.now(UTC),
            awaiting=awaiting,
        )
        if post is None:
            unposted = self._unposted.get(key)
            # Rebuilt until it holds a marker, so the marker goes where the
            # asking message is known to be now: its post can be mapped
            # between one attempt and the next.
            if unposted is None or unposted.mark is None:
                unposted = self._unposted[key] = self._unposted_turn(
                    view, target, asked_on
                )
            await self._marks(key, unposted, view, target, waiting_behind=bool(unended))
            # A turn first seen once it had already ended well gets no status
            # where finished ones come down: its mark says how it ended.
            if view.ended and self._finished_well(view):
                post = None
            else:
                drawn_in: _Target | None = target
                mode = await self._work_mode(target, view.row)
                if mode == "thread":
                    drawn_in = await self._work_thread(
                        key, view, target, answering, asked
                    )
                elif mode == "inline":
                    # A question asked in a thread: one status reply of the
                    # agent's there, posted as the turn starts (not while it is
                    # queued) and edited from then on. It points back at the
                    # question: every turn in a thread shares the thread's one
                    # session, and the line says which question each answers.
                    drawn_in = None if view.turn.status == "queued" else target
                    content = replace(content, items=work_items(content.items))
                if drawn_in is None:
                    post = None
                else:
                    unposted.thread_ref = drawn_in.thread_ref
                    if mode == "thread" and drawn_in is not target:
                        unposted.work_message_ref = drawn_in.thread_ref
                        content = replace(content, work_thread=True, has_session=True)
                    elif mode == "inline":
                        content = replace(content, has_session=True)
                    post = await self._begin_turn(
                        key,
                        view,
                        drawn_in,
                        unposted,
                        content,
                        state,
                        drawn,
                        inline=mode == "inline",
                    )
                    if post is not None and mode == "inline":
                        await self._adapter.open_session(
                            target.channel_id,
                            target.agent_name,
                            _session_ref(post),
                            answering,
                            asked,
                        )
                        if (
                            content.interrupt_turn_id is not None
                            and self._adapter.native_stop_available()
                        ):
                            # The message went up with Switch's Stop before the
                            # session said Slack draws its own: draw it again
                            # without, so there is one.
                            drawn.status_state = None
                            self._enqueue(key, _SOON)
            if post is not None or (view.ended and unposted.mark is None):
                self._unposted.pop(key, None)
        elif post.removed_at is None:
            if self._finished_well(view):
                await self._remove_status(key, post, view)
            else:
                await self._redraw_turn(key, post, view, target, content, state, drawn)
            await self._marks(key, post, view, target, waiting_behind=bool(unended))
        else:
            await self._marks(key, post, view, target, waiting_behind=bool(unended))
        await self._steered_marks(key, view, target, steered_refs, steered_marks)
        if post is not None:
            await self._attention(post, view, target, error_summary, recipient, drawn)
        if post is not None and not view.ended:
            self._live_turns[key] = agent_id
            drawn.clock_due = self._redraw_due(drawn, elapsed)
        else:
            self._live_turns.pop(key, None)
        if post is not None and drawn.final and not was_final:
            await self._stamp_drawn(post)
        # On the turn ending, whether or not its activity message took its
        # last redraw: the work message is a message of its own, and a turn
        # whose activity is wedged or was given up on still has one to settle.
        if (
            post is not None
            and view.ended
            and post.work_message_ref is not None
            and post.work_finished_at is None
        ):
            await self._finish_work_thread(key, post, view, target, content)
        if drawn.status != view.turn.status:
            drawn.status = view.turn.status
            # The other waiting turns' stop controls name this session's
            # running turn, which may just have changed.
            for other in unended:
                self._enqueue(("turn", agent_id, session_id, other), _SOON)

    async def _asked_question(
        self,
        db: AsyncSession,
        key: _Key,
        view: TurnView,
        channel_id: str,
        asked_on: str | None,
        thread_ref: str | None,
    ) -> AskedQuestion | None:
        """The message a turn answers, as a work thread points back at it.

        A message that only mentioned the agent was a nudge for the one its
        sender posted just before it, in the same place (the channel root, or
        the same thread) and within a few minutes: that one is the question,
        and what is pointed at. Otherwise
        the asking message itself, named by nothing when it said nothing else.

        Read once per turn and remembered. Not remembered while the asking
        message has no platform ref yet, so a later draw can find it.
        """
        known = self._asked.get(key)
        if known is not None:
            return known
        if asked_on is None or view.row.message_id is None:
            return None
        message = await db.scalar(
            select(Message)
            .where(
                Message.room_id == view.row.room_id,
                Message.transport_event_id == view.row.message_id,
            )
            .limit(1)
        )
        ref, text = asked_on, question_snippet(message.body or "") if message else ""
        if message is not None and not text:
            before = await db.scalar(
                select(Message)
                .where(
                    Message.room_id == message.room_id,
                    Message.sender_id == message.sender_id,
                    Message.seq < message.seq,
                    # Where the mention was: at the root, the root; in a
                    # thread, that thread, its first message included.
                    or_(
                        Message.thread_root_event_id.is_not_distinct_from(
                            message.thread_root_event_id
                        ),
                        Message.transport_event_id == message.thread_root_event_id,
                    ),
                    Message.event_type == "m.room.message",
                    # Typed as text on the model, but a timestamp in the table.
                    Message.sent_at >= _as_datetime(message.sent_at) - _NUDGE_WINDOW,
                )
                .order_by(Message.seq.desc())
                .limit(1)
            )
            if before is not None:
                before = await _group_start(db, before)
            if before is not None and (snippet := question_snippet(before.body or "")):
                text = snippet
                ref = (
                    await self._platform_ref(db, channel_id, before.transport_event_id)
                    or asked_on
                )
        # A question asked in a thread is a reply there, unless the nudge
        # pointed at the thread's first message.
        asked = AskedQuestion(
            message_ref=ref,
            text=text,
            thread_ref=thread_ref if thread_ref != ref else None,
        )
        self._asked[key] = asked
        if len(self._asked) > _MAX_ASKED:
            self._asked.popitem(last=False)
        return asked

    async def _work_mode(
        self, target: _Target, turn_row: AgentSessionActivityItem | None = None
    ) -> WorkThreadsMode | None:
        """How a turn here is drawn, if not in the asker's thread as usual.

        The room's `!work-threads` setting, where the question was asked at the
        channel root and the platform does this in this channel. A question
        asked in a thread keeps its work in that thread, since it cannot be
        nested any deeper, but is drawn inline there whichever the setting:
        one status message of the agent's, edited in place, with the agent
        session on the thread. `turn_row` None asks only about the room and
        the platform.
        """
        if target.work_mode is None:
            return None
        if turn_row is not None and not _known_root_turn(turn_row):
            if not _known_thread_turn(turn_row) or target.thread_ref is None:
                return None
            if not await self._adapter.hosts_work_threads(target.channel_id):
                return None
            return "inline"
        if not await self._adapter.hosts_work_threads(target.channel_id):
            return None
        return "thread"

    async def _work_thread(
        self,
        key: _Key,
        view: TurnView,
        target: _Target,
        answering: str | None,
        asked: AskedQuestion | None,
    ) -> _Target | None:
        """Where a turn with a work thread is drawn, posting its message if due.

        The work message goes up as the turn starts, before the agent has said
        or done anything, so it comes before whatever the agent posts first.
        Not while the turn is queued, when nothing is happening yet. It stays
        when the turn ends, edited to say how it ended.

        The work message is remembered per turn in this process until the
        turn's own message is stored, which records it; a turn dropped before
        then has it settled anyway (`_settle_orphaned_work`). A refusal leaves
        the turn drawn in the asker's thread, as without a work thread.
        """
        known = self._work_messages.get(key)
        work_ref = known.ref if known is not None else None
        if work_ref is None:
            if view.turn.status == "queued":
                return None
            try:
                work_ref = await self._adapter.open_work_message(
                    target.channel_id,
                    target.agent_name,
                    f"{target.agent_name} is working on this",
                    answering,
                    asked=asked,
                )
            except RichContentThrottled:
                raise
            except RichContentFailed as error:
                logger.warning(
                    "Could not post the work message for turn %s in channel %s "
                    "(%s); drawing the turn in the asker's thread instead.",
                    view.turn.turn_id,
                    target.channel_id,
                    error,
                )
                return target
            self._work_messages[key] = _WorkMessage(
                work_ref, target.channel_id, target.agent_name, asked
            )
        return replace(target, thread_ref=work_ref)

    async def _finish_work_thread(
        self,
        key: _Key,
        post: TurnStatusPost,
        view: TurnView,
        target: _Target,
        content: TurnActivity,
    ) -> None:
        """End a work thread: the work message says how the turn ended.

        It stays where it was, with its thread, as the record of the turn:
        the steps a click away, and its session still listed in the asker's
        Agents & tools, which deleting the message would end. An inline
        status message is the record the same way, unless its turn only
        talked.
        """
        work_ref = post.work_message_ref
        assert work_ref is not None
        # Calls to Switch's own room tools are talking, not work: a turn made
        # only of those has nothing to show, and they are left out of the plan
        # and its count.
        worked = work_items(view.items)
        content = replace(content, items=worked)
        removed = False
        nothing_to_show = view.turn.status == "completed" and not any(
            is_tool_call(item) for item in worked
        )
        if _inline(post):
            # The status message is the record, kept as it was last drawn,
            # unless the turn only talked.
            # A thread's session is shared by every turn drawn in it: left
            # working while another of them still is.
            shared = await self._shares_session_with_a_running_turn(post)
            if nothing_to_show:
                try:
                    await self._adapter.remove_status_message(
                        target.channel_id,
                        work_ref,
                        session_ref=_session_ref(post),
                        end_session=not shared,
                    )
                    removed = True
                except RemovalFailed as error:
                    logger.warning(
                        "Keeping the status message of turn %s, which only talked: %s",
                        view.turn.turn_id,
                        error,
                    )
            if not removed and not shared:
                await self._adapter.close_session(
                    target.channel_id,
                    target.agent_name,
                    _session_ref(post),
                    turn_state(
                        worked,
                        view.turn,
                        tool_detail=True,
                        elapsed_seconds=content.elapsed_seconds,
                        stopped_by=post.stopped_by,
                    ),
                )
            await self._work_finished(post, work_ref if removed else None)
            return
        if post.earlier_post_ids:
            # Streams the platform closed partway, showing steps as failed;
            # the turn is drawn whole in the one that replaced them.
            try:
                await self._adapter.remove_replaced_streams(
                    target.channel_id, post.earlier_post_ids
                )
            except Exception:
                logger.exception(
                    "Could not remove the closed streams of turn %s.",
                    view.turn.turn_id,
                )
        summary = turn_state(
            worked,
            view.turn,
            tool_detail=True,
            elapsed_seconds=content.elapsed_seconds,
            stopped_by=post.stopped_by,
        )
        try:
            await self._adapter.settle_work_message(
                target.channel_id,
                target.agent_name,
                work_ref,
                summary,
                asked=content.asked,
                ending=WorkEnding(
                    *work_ending(
                        worked,
                        view.turn,
                        elapsed_seconds=content.elapsed_seconds,
                        stopped_by=post.stopped_by,
                    ),
                    failed=view.turn.status != "completed",
                ),
            )
        except Exception:
            logger.exception(
                "Could not write how turn %s ended into its work message %s.",
                view.turn.turn_id,
                work_ref,
            )
        await self._work_finished(post, None)
        self._work_messages.pop(key, None)

    async def _settle_orphaned_work(self) -> None:
        """Settle the work messages of turns dropped before their ending ran.

        Each says the turn ended, its steps not shown, and its session is set
        back to done, so neither goes on saying the agent is working. The work
        message is the one remembered in this process, or the one the turn's
        row records. A turn whose row says its ending ran is left alone.
        Best effort: a failure is logged, and the turn is not tried again.
        """
        while self._orphaned_work:
            key, known = self._orphaned_work.popitem()
            if key[0] != "turn":
                continue
            _, agent_id, session_id, turn_id = key
            try:
                async with tenant_session(self._sessions, self._tenant_id) as db:
                    row = await self._turn_posts.get(
                        db,
                        self._bridge_id,
                        agent_id,
                        session_id,
                        turn_id,
                        for_update=False,
                    )
                    agent = await db.get(Agent, agent_id)
                    db.expunge_all()
                if row is not None and (
                    row.work_message_ref is None or row.work_finished_at is not None
                ):
                    continue
                if row is not None and agent is not None and _inline(row):
                    await self._adapter.close_session(
                        row.external_channel_id,
                        agent.name,
                        _session_ref(row),
                        _ORPHAN_ENDING.details,
                    )
                else:
                    work = known or (
                        _WorkMessage(
                            row.work_message_ref,
                            row.external_channel_id,
                            agent.name,
                            None,
                        )
                        if row is not None
                        and row.work_message_ref is not None
                        and agent is not None
                        else None
                    )
                    if work is None:
                        continue
                    await self._adapter.settle_work_message(
                        work.channel_id,
                        work.agent_name,
                        work.ref,
                        _ORPHAN_ENDING.details,
                        asked=work.asked,
                        ending=_ORPHAN_ENDING,
                    )
                if row is not None:
                    await self._work_finished(row, None)
            except Exception:
                logger.exception(
                    "Could not settle the work message of %s, which was dropped "
                    "before its ending ran; it may still say the agent is working.",
                    key,
                )

    async def _shares_session_with_a_running_turn(self, post: TurnStatusPost) -> bool:
        async with tenant_session(self._sessions, self._tenant_id) as db:
            return await self._turn_posts.others_unfinished_in_thread(db, post)

    async def _work_finished(self, post: TurnStatusPost, folded: str | None) -> None:
        """Record that a turn's work message has had its ending."""
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.work_finished_at = func.now()
                stored.folded_into = folded
        post.work_finished_at = datetime.now(UTC)
        post.folded_into = folded

    def _redraw_due(self, drawn: _TurnDrawn, elapsed: float | None) -> datetime:
        """When a running turn is next due a redraw with no change of its own."""
        now = datetime.now(UTC)
        until = self._adapter.clock_redraws_for_seconds
        due = (
            _NEVER
            if until is not None and elapsed is not None and elapsed >= until
            else now
            + timedelta(
                seconds=_until_the_clock_moves(
                    elapsed, self._adapter.clock_redraw_seconds
                )
            )
        )
        closes_at = drawn.platform_closes_at
        if closes_at is not None and now < closes_at + _AFTER_PLATFORM_CLOSE < due:
            due = closes_at + _AFTER_PLATFORM_CLOSE
        return due

    def _forget_turn(self, key: _Key) -> None:
        """Stop watching a turn that is gone, or no longer published here."""
        self._live_turns.pop(key, None)
        # Its work message, if it has one, would otherwise say "Working on…"
        # for good.
        self._orphaned_work[key] = self._work_messages.pop(key, None)
        self._asked.pop(key, None)
        self._drop_unposted(key)

    def _drop_unposted(self, key: _Key) -> None:
        """Forget a turn's unposted row, saying so if it leaves a marker behind.

        Nothing is asked of the platform: a turn that stops being published
        here keeps its marker whether or not its message was posted.
        """
        unposted = self._unposted.pop(key, None)
        if unposted is not None and unposted.mark is not None:
            logger.warning(
                "No longer publishing turn %s of session %s, whose message was "
                "never posted; the %s marker on %s in channel %s stays there.",
                unposted.turn_id,
                unposted.session_id,
                unposted.mark,
                unposted.reaction_message_ref,
                unposted.external_channel_id,
            )

    async def _stamp_drawn(self, post: TurnStatusPost) -> None:
        """Record that the turn's message shows how it ended, for the next resync."""
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.updated_at = func.now()

    def _remembered(self, key: _Key) -> _TurnDrawn:
        drawn = self._drawn.get(key)
        if drawn is None:
            drawn = self._drawn[key] = _TurnDrawn()
        self._drawn.move_to_end(key)
        while len(self._drawn) > _MAX_REMEMBERED_TURNS:
            self._drawn.popitem(last=False)
        return drawn

    async def _running_turn(
        self, db: AsyncSession, agent_id: str, session_id: str
    ) -> str | None:
        """The turn a stop control would end: the session's running one, if any."""
        running = [
            row.turn_id
            for row in await self._activity.turns_of_session(db, agent_id, session_id)
            if row.status == "running"
        ]
        return running[-1] if running else None

    def _unposted_turn(
        self, view: TurnView, target: _Target, asked_on: str | None
    ) -> TurnStatusPost:
        """The turn's row before its message exists, to carry its marker until then."""
        return TurnStatusPost(
            tenant_id=self._tenant_id,
            bridge_id=self._bridge_id,
            agent_id=view.row.agent_id,
            session_id=view.row.session_id,
            turn_id=view.turn.turn_id,
            external_channel_id=target.channel_id,
            thread_ref=target.thread_ref,
            reaction_message_ref=asked_on,
            mark=None,
            attention_post_id=None,
        )

    async def _begin_turn(
        self,
        key: _Key,
        view: TurnView,
        target: _Target,
        post: TurnStatusPost,
        content: TurnActivity,
        state: str,
        drawn: _TurnDrawn,
        *,
        inline: bool,
    ) -> TurnStatusPost | None:
        """Post the turn in its thread, or at the channel root with none to thread under.

        `inline` (a question asked in a thread of a room with work threads):
        the message is the turn's work message as well, recorded as such so
        its ending finds it.

        `post` is the turn's row as it stood before the message, marker and
        all, and is stored once the platform has the message. One the platform
        made but could not draw into is kept and drawn into later, rather than
        posted a second time: after the wait, where it asked for one.

        Once per turn, which is why the "agent has started" nudge belongs here.
        A refusal is logged; the next change to the turn tries again, and an
        ended turn is tried again after a wait.
        """
        await self._nudge(view, target, post, drawn)
        drew = True
        try:
            ref = await self._adapter.post_rich(
                target.channel_id, target.agent_name, content, target.thread_ref
            )
        except RichContentFailedAfterPost as failed:
            ref = failed.ref
            drew = False
            if isinstance(failed, RichContentThrottled):
                logger.warning(
                    "%s made the message for turn %s in channel %s but asked for "
                    "a %.1fs wait before drawing the turn into it; drawing it then.",
                    self._adapter.platform_name,
                    view.turn.turn_id,
                    target.channel_id,
                    failed.retry_after,
                )
                self._enqueue_later(key, failed.retry_after, _SOON)
            else:
                what_next = self._retry_ended_turn(key, failed, view.ended)
                logger.error(
                    "%s made the message for turn %s in channel %s but could not "
                    "draw the turn into it: %s. %s",
                    self._adapter.platform_name,
                    view.turn.turn_id,
                    target.channel_id,
                    failed,
                    what_next,
                )
        except RichContentThrottled:
            raise
        except RichContentFailed as error:
            what_next = self._retry_ended_turn(key, error, view.ended)
            logger.error(
                "Could not post the activity for turn %s of session %s in "
                "channel %s: %s. The channel shows what the agent asked without "
                "what it did. %s",
                view.turn.turn_id,
                view.row.session_id,
                target.channel_id,
                error,
                what_next,
            )
            return None
        closes_in = self._adapter.activity_closes_in(ref)
        drawn.platform_closes_at = (
            None
            if closes_in is None
            else datetime.now(UTC) + timedelta(seconds=closes_in)
        )
        post.external_post_id = ref
        if inline:
            post.work_message_ref = ref
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            await self._turn_posts.create(db, post)
            db.expunge(post)
        if drew:
            self._retries.clear(key)
            drawn.status_state = state
            drawn.final = view.ended
        return post

    async def _nudge(
        self, view: TurnView, target: _Target, post: TurnStatusPost, drawn: _TurnDrawn
    ) -> None:
        """Tell the platform the agent has started, once per turn, where it was asked."""
        if view.ended or drawn.nudged:
            return
        drawn.nudged = True
        await self._adapter.notify_working(
            target.channel_id,
            target.agent_name,
            # Asked at the channel root, whoever is waiting is watching the
            # root, wherever the turn's status goes.
            None
            if post.reaction_message_ref == target.thread_ref
            else target.thread_ref,
        )

    async def _redraw_turn(
        self,
        key: _Key,
        post: TurnStatusPost,
        view: TurnView,
        target: _Target,
        content: TurnActivity,
        state: str,
        drawn: _TurnDrawn,
    ) -> None:
        """Rewrite the turn's message as the turn now stands, unless nothing shown moved."""
        if drawn.wedged or post.folded_into is not None:
            # A folded turn's messages are gone: its plan is under the answer.
            return
        if drawn.status_state == state and (not view.ended or drawn.final):
            return
        try:
            moved = await self._adapter.update_rich(
                post.external_channel_id,
                target.agent_name,
                post.external_post_id,
                content,
                post.thread_ref,
            )
        except RichContentThrottled:
            raise
        except RichContentWedged as wedged:
            logger.error("%s", wedged)
            drawn.wedged = True
            await self._say_wedged(post, view, target)
            return
        except RichContentFailed as error:
            what_next = self._retry_ended_turn(key, error, view.ended)
            logger.error(
                "Could not update the activity for turn %s of session %s in "
                "channel %s: %s. %s",
                view.turn.turn_id,
                view.row.session_id,
                post.external_channel_id,
                error,
                what_next,
            )
            return
        if moved is not None and moved != post.external_post_id:
            await self._moved_to(post, moved, drawn)
        drawn.status_state = state
        drawn.final = view.ended
        self._retries.clear(key)

    async def _moved_to(
        self, post: TurnStatusPost, moved: str, drawn: _TurnDrawn
    ) -> None:
        """Record that the turn is drawn in a new message from now on.

        The one it leaves is kept with the turn, so its ending can remove it
        along with the rest of the work thread.
        """
        earlier = [*(post.earlier_post_ids or []), post.external_post_id]
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.earlier_post_ids = earlier
                stored.external_post_id = moved
        post.earlier_post_ids = earlier
        post.external_post_id = moved
        closes_in = self._adapter.activity_closes_in(moved)
        drawn.platform_closes_at = (
            None
            if closes_in is None
            else datetime.now(UTC) + timedelta(seconds=closes_in)
        )

    async def _say_wedged(
        self, post: TurnStatusPost, view: TurnView, target: _Target
    ) -> None:
        """Tell the channel the message above has stopped for good, while anyone is looking."""
        age = datetime.now(UTC) - view.row.created_at
        if age > _WEDGE_NOTICE_MAX_AGE:
            logger.warning(
                "Not saying that the activity message %s is frozen: its turn "
                "started %.0f minutes ago, so a reply under it now would reach "
                "nobody still looking at it.",
                post.external_post_id,
                age.total_seconds() / 60,
            )
            return
        try:
            posted = await self._adapter.send_message(
                post.external_channel_id,
                target.agent_name,
                _WEDGE_NOTICE,
                post.thread_ref,
            )
        except Exception:
            logger.exception(
                "Could not say that the activity message %s for turn %s is "
                "frozen. The message stays as it is, unexplained.",
                post.external_post_id,
                view.turn.turn_id,
            )
            return
        if posted is None:
            logger.error(
                "The platform would not take the message saying that the "
                "activity message %s for turn %s is frozen.",
                post.external_post_id,
                view.turn.turn_id,
            )

    # ── The marker on the asking message ──────────────────────────────────────

    async def _marks(
        self,
        key: _Key,
        post: TurnStatusPost,
        view: TurnView,
        target: _Target,
        *,
        waiting_behind: bool,
    ) -> None:
        """Put the one marker the turn's state earns on the asking message, and
        take it off when the turn ends.

        The marker is recorded before the platform is asked, so a request that
        fails without an answer still counts as a marker that may be there.
        """
        if (
            not self._adapter.supports_activity_reactions
            or post.reaction_message_ref is None
        ):
            return
        if view.ended:
            if post.mark is not None and not await self._release_mark(
                post, target.agent_name
            ):
                self._retry_later(key)
                return
            await self._mark_how_it_ended(key, post, view, target)
            return
        # A turn is reported queued for a moment before it starts even when
        # nothing is ahead of it; the queued mark is only worth showing when
        # another turn of the session really is in the way.
        wanted: Mark = (
            "queued"
            if self._adapter.supports_queue_reaction
            and view.turn.status == "queued"
            and waiting_behind
            else "working"
        )
        if post.mark == wanted and key not in self._unsure_marks:
            return
        if post.mark is not None and post.mark != wanted:
            if not await self._release_mark(post, target.agent_name):
                return
        await self._record_mark(post, wanted)
        try:
            await self._adapter.mark_activity(
                post.external_channel_id,
                post.reaction_message_ref,
                agent_name=target.agent_name,
                mark=wanted,
                on=True,
                force=True,
            )
        except ActivityMarkRefused as refusal:
            logger.warning("%s The turn goes on without the mark.", refusal)
            self._unsure_marks.discard(key)
            await self._record_mark(post, None)
        except Exception:
            logger.warning(
                "Could not add the %s reaction on %s in %s; trying again with "
                "the turn's next change.",
                wanted,
                post.reaction_message_ref,
                post.external_channel_id,
                exc_info=True,
            )
            self._unsure_marks.add(key)
        else:
            self._unsure_marks.discard(key)

    async def _mark_how_it_ended(
        self, key: _Key, post: TurnStatusPost, view: TurnView, target: _Target
    ) -> None:
        """Leave how the turn ended on the asking message, where that mark is
        the record in place of the status (`removes_finished_status`).

        Added once and never taken off. Not recorded: adding a mark the message
        already carries changes nothing, so asking again after a restart is
        harmless. A turn whose status stays gets none, its status saying how it
        ended: one that failed, and one that was stopped where the platform
        `keeps_stopped_status`.
        """
        if not self._finished_well(view):
            return
        mark: Literal["done", "stopped"] | None = (
            "done"
            if view.turn.status == "completed"
            else "stopped"
            if view.turn.status == "interrupted"
            else None
        )
        drawn = self._remembered(key)
        if mark is None or drawn.ended_marked or post.reaction_message_ref is None:
            return
        try:
            await self._adapter.mark_activity(
                post.external_channel_id,
                post.reaction_message_ref,
                agent_name=target.agent_name,
                mark=mark,
                on=True,
                force=True,
            )
        except ActivityMarkRefused as refusal:
            logger.warning("%s The turn ends without it.", refusal)
        except Exception:
            logger.warning(
                "Could not add the %s reaction on %s in %s; trying again.",
                mark,
                post.reaction_message_ref,
                post.external_channel_id,
                exc_info=True,
            )
            self._retry_later(key)
            return
        drawn.ended_marked = True

    def _finished_well(self, view: TurnView) -> bool:
        """Whether the turn's status comes down now (`removes_finished_status`)."""
        if not self._adapter.removes_finished_status:
            return False
        if view.turn.status == "interrupted":
            return not self._adapter.keeps_stopped_status
        return view.turn.status == "completed"

    async def _remove_status(
        self, key: _Key, post: TurnStatusPost, view: TurnView
    ) -> None:
        """Take a finished turn's status down, and record that it is gone.

        The row stays, so the turn's marks keep their accounting, and with
        `removed_at` set nothing draws into the message again. A refusal is
        tried again after a wait; the status meanwhile still shows the turn
        as it last was.
        """
        try:
            await self._adapter.remove_publication(
                post.external_channel_id, post.external_post_id
            )
        except RichContentThrottled:
            raise
        except RemovalFailed as refusal:
            delay = self._retries.next(key)
            logger.warning(
                "Turn %s of session %s has ended but %s would not take its status "
                "%s down in channel %s: %s. Trying again in %.0fs.",
                view.turn.turn_id,
                view.row.session_id,
                self._adapter.platform_name,
                post.external_post_id,
                post.external_channel_id,
                refusal,
                delay,
            )
            self._enqueue_later(key, delay, _SOON)
            return
        removed = datetime.now(UTC)
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.removed_at = removed
        post.removed_at = removed
        self._retries.clear(key)

    async def _steered_marks(
        self,
        key: _Key,
        view: TurnView,
        target: _Target,
        refs: dict[str, str | None],
        stored: list[SteeredMessageMark],
    ) -> None:
        """Put the working marker on each message steered into the turn while
        it runs, and take it off when the turn ends.

        A steered message has no turn of its own to carry a marker, so without
        this a person who corrected the agent mid-turn would see nothing on
        their message. Recorded before the platform is asked, as `_marks` does.
        """
        if not self._adapter.supports_activity_reactions:
            return
        held = {mark.message_id: mark for mark in stored}
        if view.ended:
            for mark in held.values():
                if mark.marked and not await self._release_steered_mark(
                    mark, target.agent_name
                ):
                    self._retry_later(key)
            return
        for message_id, ref in refs.items():
            existing = held.get(message_id)
            # Not on the platform yet: the next change to the turn tries again.
            if ref is None or (existing is not None and existing.marked):
                continue
            mark = SteeredMessageMark(
                tenant_id=self._tenant_id,
                bridge_id=self._bridge_id,
                agent_id=view.row.agent_id,
                session_id=view.row.session_id,
                turn_id=view.turn.turn_id,
                message_id=message_id,
                external_channel_id=target.channel_id,
                reaction_message_ref=ref,
                marked=True,
            )
            await self._record_steered_mark(mark)
            try:
                await self._adapter.mark_activity(
                    target.channel_id,
                    ref,
                    agent_name=target.agent_name,
                    mark="working",
                    on=True,
                    force=True,
                )
            except ActivityMarkRefused as refusal:
                logger.warning("%s The steered message goes without the mark.", refusal)
                mark.marked = False
                await self._record_steered_mark(mark)
            except Exception:
                logger.warning(
                    "Could not add the working reaction on steered message %s in %s; "
                    "it is taken off with the turn either way.",
                    ref,
                    target.channel_id,
                    exc_info=True,
                )

    async def _release_steered_mark(
        self, mark: SteeredMessageMark, agent_name: str
    ) -> bool:
        """Take a steered message's marker off, unless another turn still holds it.

        False when the platform could not be asked, so it is tried again.
        """
        async with tenant_session(self._sessions, self._tenant_id) as db:
            probe = TurnStatusPost(
                bridge_id=mark.bridge_id,
                agent_id=mark.agent_id,
                session_id=mark.session_id,
                turn_id=mark.turn_id,
                external_channel_id=mark.external_channel_id,
                reaction_message_ref=mark.reaction_message_ref,
            )
            per_agent = self._adapter.activity_reactions_per_agent
            turns = await self._turn_posts.other_holders(
                db, probe, "working", same_agent=per_agent
            )
            others = [
                other
                for other in await self._steered_marks_store.holders(
                    db,
                    mark.bridge_id,
                    mark.external_channel_id,
                    mark.reaction_message_ref,
                )
                if (other.agent_id, other.session_id, other.turn_id)
                != (mark.agent_id, mark.session_id, mark.turn_id)
                and (not per_agent or other.agent_id == mark.agent_id)
            ]
        if not turns and not others:
            try:
                await self._adapter.mark_activity(
                    mark.external_channel_id,
                    mark.reaction_message_ref,
                    agent_name=agent_name,
                    mark="working",
                    on=False,
                    force=True,
                )
            except ActivityMarkRefused as refusal:
                logger.error("%s The working marker may stay on the message.", refusal)
            except Exception:
                logger.warning(
                    "Could not remove the working reaction on steered message %s in %s.",
                    mark.reaction_message_ref,
                    mark.external_channel_id,
                    exc_info=True,
                )
                return False
        mark.marked = False
        await self._record_steered_mark(mark)
        return True

    async def _record_steered_mark(self, mark: SteeredMessageMark) -> None:
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            await self._steered_marks_store.record(db, mark)

    async def _release_mark(self, post: TurnStatusPost, agent_name: str) -> bool:
        """Take this turn's marker off, unless another turn still holds the same one.

        Two turns can hang off one asking message; the last to let go removes
        it. Where every agent reacts as one bot there is a single marker
        between them, and where each reacts as its own there is one apiece.
        False when the platform could not be asked, so it is tried again.
        """
        mark = post.mark
        assert mark is not None and post.reaction_message_ref is not None
        async with tenant_session(self._sessions, self._tenant_id) as db:
            holders = await self._turn_posts.other_holders(
                db,
                post,
                mark,
                same_agent=self._adapter.activity_reactions_per_agent,
            )
        holders += self._unposted_holders(post, mark)
        if not holders:
            try:
                await self._adapter.mark_activity(
                    post.external_channel_id,
                    post.reaction_message_ref,
                    agent_name=agent_name,
                    mark=cast(Mark, mark),
                    on=False,
                    force=True,
                )
            except ActivityMarkRefused as refusal:
                logger.error("%s The %s marker may stay on the message.", refusal, mark)
            except Exception:
                logger.warning(
                    "Could not remove the %s reaction on %s in %s.",
                    mark,
                    post.reaction_message_ref,
                    post.external_channel_id,
                    exc_info=True,
                )
                return False
        await self._record_mark(post, None)
        return True

    def _unposted_holders(self, post: TurnStatusPost, mark: str) -> int:
        """Other turns holding `mark` on the same asking message whose own
        message is not posted yet. Their rows are not stored, so the database
        cannot count them."""
        per_agent = self._adapter.activity_reactions_per_agent
        return sum(
            1
            for other in self._unposted.values()
            if other is not post
            and other.mark == mark
            and other.external_channel_id == post.external_channel_id
            and other.reaction_message_ref == post.reaction_message_ref
            and (not per_agent or other.agent_id == post.agent_id)
        )

    async def _record_mark(self, post: TurnStatusPost, mark: Mark | None) -> None:
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.mark = mark
        post.mark = mark

    # ── The "turn is stuck" message ───────────────────────────────────────────

    async def _attention(
        self,
        post: TurnStatusPost,
        view: TurnView,
        target: _Target,
        error_summary: str | None,
        recipient: str | None,
        drawn: _TurnDrawn,
    ) -> None:
        """One message per turn saying somebody has to act, cleared once nobody does.

        Posted, not edited in, because a post notifies and an edit does not.
        """
        if not self._adapter.separate_attention_slot:
            return
        if error_summary is None and post.attention_post_id is None:
            return
        if error_summary is None and self._adapter.removes_cleared_attention:
            await self._remove_attention(post)
            drawn.attention_state = None
            return
        state = error_summary or view.turn.status
        if post.attention_post_id is not None and drawn.attention_state == state:
            return
        content = TurnActivity(
            [],
            view.turn,
            status_only=True,
            notify_unreachable=bool(error_summary)
            and recipient is None
            and self._adapter.notifies_only_by_mention,
            error_summary=error_summary,
        )
        try:
            if post.attention_post_id is None:
                ref = await self._adapter.post_rich(
                    post.external_channel_id,
                    target.agent_name,
                    replace(content, notify_external_id=recipient),
                    post.thread_ref,
                )
                async with (
                    tenant_session(self._sessions, self._tenant_id) as db,
                    db.begin(),
                ):
                    stored = await self._turn_posts.get(
                        db,
                        self._bridge_id,
                        post.agent_id,
                        post.session_id,
                        post.turn_id,
                        for_update=True,
                    )
                    if stored is not None:
                        stored.attention_post_id = ref
                post.attention_post_id = ref
            else:
                await self._adapter.update_rich(
                    post.external_channel_id,
                    target.agent_name,
                    post.attention_post_id,
                    content,
                    post.thread_ref,
                )
        except RichContentThrottled:
            raise
        except RichContentWedged as wedged:
            logger.error("%s", wedged)
        except RichContentFailed as error:
            logger.error(
                "Could not draw the attention message for turn %s in channel "
                "%s: %s. The next change to the turn will try again.",
                view.turn.turn_id,
                post.external_channel_id,
                error,
            )
            return
        drawn.attention_state = state

    async def _remove_attention(self, post: TurnStatusPost) -> None:
        """Take down an attention post nobody has to act on any more.

        Its row forgets it only once the platform says it is gone, so a refusal
        is tried again on the turn's next change, and a problem that comes back
        later gets a post of its own that notifies again.
        """
        assert post.attention_post_id is not None
        try:
            await self._adapter.remove_publication(
                post.external_channel_id, post.attention_post_id
            )
        except RemovalFailed as refusal:
            logger.warning(
                "The attention message for turn %s in channel %s is no longer "
                "needed but %s would not take it down: %s. It stays until the "
                "turn's next change tries again.",
                post.turn_id,
                post.external_channel_id,
                self._adapter.platform_name,
                refusal,
            )
            return
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            stored = await self._turn_posts.get(
                db,
                self._bridge_id,
                post.agent_id,
                post.session_id,
                post.turn_id,
                for_update=True,
            )
            if stored is not None:
                stored.attention_post_id = None
        post.attention_post_id = None

    # ── Read back for a control pressed on a turn's message ───────────────────

    async def activity_shown_at(
        self, channel_id: str, ref: str
    ) -> ActivitySnapshot | None:
        """The turn behind a message, for an adapter that offers its activity:
        the turn a message of ours is showing, or else the latest turn the
        message at `ref` asked an agent for.

        The second is for a platform that offers the activity from the asking
        message itself (Discord's Apps menu), which is the one place left to
        offer it once a finished turn's status has come down
        (`removes_finished_status`).
        """
        async with tenant_session(self._sessions, self._tenant_id) as db:
            found = await self._turn_at(db, channel_id, ref)
            view = found[0] if found is not None else None
            if view is None:
                view = await self._turn_asked_at(db, channel_id, ref)
            if view is None:
                return None
            now: datetime = (await db.execute(select(func.now()))).scalar_one()
        return ActivitySnapshot(
            items=view.items,
            turn=view.turn,
            elapsed_seconds=view.elapsed_seconds(now),
            read_at=now,
        )

    async def record_stopper(
        self, channel_id: str, ref: str, turn_id: str, name: str
    ) -> None:
        """Remember who asked to stop the turn the message at `ref` shows, so
        its ending says "Stopped by <name>.". Kept only if the turn did end
        interrupted: the name is drawn for an interrupted turn and no other.
        """
        async with tenant_session(self._sessions, self._tenant_id) as db, db.begin():
            post = await self._turn_posts.at(
                db, self._bridge_id, channel_id, ref
            ) or await self._turn_posts.latest_in_thread(
                db, self._bridge_id, channel_id, ref
            )
            if post is None or post.turn_id != turn_id:
                return
            post.stopped_by = name
            key: _Key = ("turn", post.agent_id, post.session_id, post.turn_id)
        self._enqueue(key, _SOON)

    async def stop_target(self, channel_id: str, ref: str) -> StopTarget | None:
        """What a Stop control on the message at `ref` would stop, or None.

        `ref` is a message of ours, or, for Slack's own Stop on a session in a
        thread, the thread: the turn then is the one last drawn there.
        """
        async with tenant_session(self._sessions, self._tenant_id) as db:
            found = await self._turn_at(db, channel_id, ref, in_thread=True)
            if found is None:
                return None
            view, running, post = found
        assert view.row.room_id is not None
        return StopTarget(
            agent_id=view.row.agent_id,
            session_id=view.row.session_id,
            room_id=view.row.room_id,
            thread_id=view.row.thread_id,
            running_turn_id=running,
            turn_id=view.turn.turn_id,
            thread_ref=post.thread_ref,
        )

    async def _turn_at(
        self, db: AsyncSession, channel_id: str, ref: str, *, in_thread: bool = False
    ) -> tuple[TurnView, str | None, TurnStatusPost] | None:
        """The turn behind a message, re-checked the way drawing it was checked.

        `in_thread`: where no message of ours is at `ref`, the turn last drawn
        in the thread it begins.
        """
        post = await self._turn_posts.at(db, self._bridge_id, channel_id, ref)
        if post is None and in_thread:
            post = await self._turn_posts.latest_in_thread(
                db, self._bridge_id, channel_id, ref
            )
        if post is None:
            return None
        view = turn_view(
            await self._activity.turn(db, post.agent_id, post.session_id, post.turn_id)
        )
        if view is None or not await self._published_here(db, view, channel_id):
            return None
        return view, await self._running_turn(db, post.agent_id, post.session_id), post

    async def _turn_asked_at(
        self, db: AsyncSession, channel_id: str, ref: str
    ) -> TurnView | None:
        """The latest turn the platform's message at `ref` started, checked the
        way drawing it is: a room on this bridge, in this channel, with the
        agent still in it."""
        event_id = await db.scalar(
            select(BridgeMessageMap.transport_event_id).where(
                BridgeMessageMap.bridge_id == self._bridge_id,
                BridgeMessageMap.external_channel_id == channel_id,
                BridgeMessageMap.external_post_id == ref,
            )
        )
        if event_id is None:
            return None
        row = await db.scalar(
            select(AgentSessionActivityItem)
            .where(
                AgentSessionActivityItem.message_id == event_id,
                AgentSessionActivityItem.item_id == TURN_ITEM_ID,
            )
            .order_by(AgentSessionActivityItem.created_at.desc())
            .limit(1)
        )
        if row is None:
            return None
        view = turn_view(
            await self._activity.turn(db, row.agent_id, row.session_id, row.turn_id)
        )
        if view is None or not await self._published_here(db, view, channel_id):
            return None
        return view

    async def _published_here(
        self, db: AsyncSession, view: TurnView, channel_id: str
    ) -> bool:
        """Whether the turn's room is on this bridge, in this channel, with its
        agent still a member."""
        if view.row.room_id is None:
            return False
        found = await self._rooms.get_with_membership(
            db, view.row.room_id, view.row.agent_id
        )
        return (
            found is not None
            and found[0].bridge_id == self._bridge_id
            and found[0].external_channel_id == channel_id
            and found[1]
        )


def _until_the_clock_moves(elapsed: float | None, step: float) -> float:
    """Seconds until a running turn's clock moves on by another `step`.

    A queued turn shows no clock, and is looked at again after the same while.
    """
    if elapsed is None:
        return step
    return step - elapsed % step


def _inline(post: TurnStatusPost) -> bool:
    """Whether a turn is drawn inline (a question asked in a thread of a room
    with work threads): its own message, a reply in the asker's thread, is
    its work message."""
    return (
        post.work_message_ref is not None
        and post.work_message_ref == post.external_post_id
    )


def _session_ref(post: TurnStatusPost) -> str:
    """Where an inline turn's agent session is: on its status message at the
    channel root, and on the thread for one drawn in a thread, since a
    platform session belongs to a thread, not to a reply in one."""
    return post.thread_ref or post.external_post_id


def _known_thread_turn(turn_row: AgentSessionActivityItem | None) -> bool:
    """Whether the turn is recorded and was asked in a thread."""
    return (
        turn_row is not None
        and turn_row.message_id is not None
        and turn_row.thread_id is not None
        and turn_row.thread_id != turn_row.message_id
    )


def _known_root_turn(turn_row: AgentSessionActivityItem | None) -> bool:
    """Whether the turn is recorded and was asked at the channel root. Only
    then is its card also shown in the channel: an unrecorded turn may have
    been a thread conversation the channel was never part of."""
    return (
        turn_row is not None
        and turn_row.message_id is not None
        and turn_row.thread_id in (None, turn_row.message_id)
    )


def _asked_at_root(turn_row: AgentSessionActivityItem | None) -> bool:
    """Whether the turn a request belongs to was asked at the channel root.

    Only then may its card go to the root when its thread cannot be found. A
    request whose turn is not recorded says nothing about where it was asked,
    and is treated as the root, as it always was without that record.
    """
    if turn_row is None or turn_row.message_id is None:
        return True
    return turn_row.thread_id in (None, turn_row.message_id)


#: What a work message says for a turn dropped before its ending ran: how it
#: went is not known here, so it says the turn is over and no more.
_ORPHAN_ENDING = WorkEnding(lead="Ended", details="steps not shown", failed=True)

#: How long before a bare mention its sender's question may have come.
_NUDGE_WINDOW = timedelta(minutes=5)
#: How many turns' questions are remembered between draws.
_MAX_ASKED = 1000
#: How much of a question a work thread repeats where it points back at it.
_QUESTION_SNIPPET = 80
_LEADING_MENTIONS = re.compile(r"^(?:\s*@\S+)+\s*")
_TRAILING_MENTIONS = re.compile(r"\s*(?:@\S+\s*)+$")


async def _group_start(db: AsyncSession, message: Message) -> Message:
    """The first part of the multi-file message `message` belongs to, which
    carries its text; `message` itself when it is not one, or is that part.
    A later part's body is only its file's name."""
    group = parse_attachment_group(message.content or {})
    if group is None or group[1] == 0:
        return message
    start = await db.scalar(
        select(Message)
        .where(
            Message.room_id == message.room_id,
            Message.content[ATTACHMENT_GROUP_KEY]["id"].astext == group[0],
            Message.content[ATTACHMENT_GROUP_KEY]["index"].as_integer() == 0,
        )
        .limit(1)
    )
    return start if start is not None else message


def _as_datetime(value: object) -> datetime:
    assert isinstance(value, datetime)
    return value


def question_snippet(body: str) -> str:
    """The start of what a message asked, to name it by.

    The mentions it opens and closes with are dropped, since they say whom
    it asked rather than what, and the rest is cut at a word, to one line.
    Empty for a message that was only mentions.
    """
    text = " ".join(_TRAILING_MENTIONS.sub("", _LEADING_MENTIONS.sub("", body)).split())
    if len(text) <= _QUESTION_SNIPPET:
        return text
    cut = text[: _QUESTION_SNIPPET - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:") + "…"
