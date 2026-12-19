"""A Hypothesis state machine over SessionActivityPublisher, PG LISTEN/NOTIFY, and Postgres.

Drives real `AgentSessionActivityService` writes, real `AgentSessionActivityListener`
notifications, and real `AgentSessionActivityPublisher` against `RecordingPlatform`
on real PostgreSQL:
- Multiple turns sharing two asking messages (`ASKED_1`, `ASKED_2`) so shared
  working marks are exercised across arbitrary start/step/finish interleavings.
- Tool-activity steps updating a running turn in place (`update_rich` on the
  initial `post_rich` ref, never a second `post_rich`).
- Terminal turn statuses (`completed`, `failed`, `stopped`) clearing the
  interrupt control and removing the working mark once the last running turn
  on that asking message ends.
- Approval requests opened and answered, posted once and redrawn in place.
- Publisher restarts verifying running turns and open requests reconcile
  without duplicating posts or redrawing already-ended turns.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

import hypothesis.strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.bridges.collaboration.adapter import RequestCard, TurnActivity
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ApprovalRequestPost,
    BridgeMessageMap,
    SteeredMessageMark,
    TurnStatusPost,
)
from switch_core.session_activity.listener import AgentSessionActivityListener
from switch_core.session_activity.publisher import AgentSessionActivityPublisher
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    ApprovalOption,
    PlatformPerson,
)
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.switch_core.session_activity.bridge_fixtures import (
    BridgedRoom,
    RecordingPlatform,
    make_bridged_room,
)
from tests.switch_core.session_activity.conftest import (
    AGENT,
    make_agent,
    make_person,
    pick,
)

SESSION = "session-machine"
TURN_IDS = ("turn-1", "turn-2", "turn-3")
REQ_IDS = ("req-1", "req-2", "req-3")
ASKED_MESSAGES = (
    ("sw_asked_1", "1700000000.0001"),
    ("sw_asked_2", "1700000000.0002"),
)
STEERED_BY_TURN = {
    "turn-1": ("sw_steered_1", "1700000000.0003"),
    "turn-2": ("sw_steered_2", "1700000000.0004"),
    "turn-3": ("sw_steered_3", "1700000000.0005"),
}
TERMINAL_OUTCOMES = ("completed", "interrupted", "error")
OPTIONS = [
    ApprovalOption("allow", "Allow", "accept"),
    ApprovalOption("deny", "Deny", "decline"),
]

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "started turn",
    "shared mark second turn",
    "updated tool step",
    "steered message marked",
    "finished turn",
    "cleared working mark",
    "opened approval",
    "turn awaiting approval",
    "answered approval",
    "closed approval",
    "restarted publisher",
)


@dataclass
class TurnModel:
    turn_id: str
    asking_event_id: str
    asking_post_id: str
    status: str = "running"  # running | completed | failed | stopped
    revision: int = 1
    step_count: int = 0
    post_ref: str | None = None
    steered_event_id: str | None = None
    steered_post_id: str | None = None


@dataclass
class RequestModel:
    request_id: str
    turn_id: str
    state: str = "open"  # open | resolved
    post_ref: str | None = None


async def _never_gone(channel_id: str, error: BaseException) -> bool:
    return False


class SessionActivityMachine(RuleBasedStateMachine):
    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._scope = tenant_scope(TENANT_ZERO_ID)
        self._scope.__enter__()
        self.engine = create_async_engine(self.url)
        self.listener: AgentSessionActivityListener | None = None
        self.publisher: AgentSessionActivityPublisher | None = None
        try:
            self._set_up()
        except BaseException:
            self._release()
            raise

    def _set_up(self) -> None:
        self.run(empty_the_database(self.engine))
        self.factory = create_session_factory(self.engine)
        self.service = AgentSessionActivityService(self.factory, telemetry=None)
        self.platform = RecordingPlatform()
        self.turns: dict[str, TurnModel] = {}
        self.requests: dict[str, RequestModel] = {}
        self.bridged: BridgedRoom
        self.owner_person: str
        self.run(self._seed_and_start())

    async def _seed_and_start(self) -> None:
        async with self.factory() as db, db.begin():
            owner_id = await make_agent(db, AGENT)
            self.owner_person = await make_person(db, claimed_by=owner_id)
            self.bridged = await make_bridged_room(db, member=AGENT)
            for event_id, post_id in (*ASKED_MESSAGES, *STEERED_BY_TURN.values()):
                db.add(
                    BridgeMessageMap(
                        bridge_id=self.bridged.bridge_id,
                        external_channel_id=self.bridged.channel_id,
                        transport_event_id=event_id,
                        external_post_id=post_id,
                    )
                )

        self.listener = AgentSessionActivityListener(
            lambda: create_async_engine(self.url, poolclass=NullPool)
        )
        await self.listener.start()
        await asyncio.wait_for(self.listener.connected.wait(), 5.0)
        self._start_publisher()

    def _start_publisher(self) -> None:
        assert self.listener is not None
        self.publisher = AgentSessionActivityPublisher(
            adapter=self.platform,  # type: ignore[arg-type]
            bridge_id=self.bridged.bridge_id,
            bridge_type="slack",
            bridge_name="Test workspace",
            tenant_id=TENANT_ZERO_ID,
            listener=self.listener,
            session_factory=self.factory,
            agent_online=lambda _agent_id: True,
            channel_gone=_never_gone,
        )
        self.publisher.start()

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def _release(self) -> None:
        try:
            if self.publisher is not None:
                self.loop.run_until_complete(self.publisher.stop())
                self.publisher = None
            if self.listener is not None:
                self.loop.run_until_complete(self.listener.stop())
                self.listener = None
            self.loop.run_until_complete(self.engine.dispose())
        finally:
            self._scope.__exit__(None, None, None)
            self.loop.close()

    def teardown(self) -> None:
        self._release()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _turn_draws(self, turn_id: str) -> list[Any]:
        return [
            d
            for d in self.platform.drawn
            if isinstance(d.content, TurnActivity)
            and not d.content.status_only
            and d.content.turn.turn_id == turn_id
        ]

    def _req_draws(self, request_id: str) -> list[Any]:
        return [
            d
            for d in self.platform.drawn
            if isinstance(d.content, RequestCard)
            and d.content.request.request_id == request_id
        ]

    def _running_on_post(self, post_id: str) -> list[TurnModel]:
        return [
            t
            for t in self.turns.values()
            if t.status == "running" and t.asking_post_id == post_id
        ]

    # ── Rules ─────────────────────────────────────────────────────────────────

    @rule(
        turn_id=st.sampled_from(TURN_IDS),
        msg_idx=st.integers(0, len(ASKED_MESSAGES) - 1),
        queued=st.booleans(),
    )
    def start_turn(self, turn_id: str, msg_idx: int, queued: bool = False) -> None:
        if turn_id in self.turns:
            return
        event_id, post_id = ASKED_MESSAGES[msg_idx]
        already_running_on_post = bool(self._running_on_post(post_id))
        any_running_in_session = any(t.status == "running" for t in self.turns.values())
        expected_queued_mark = "queued" if any_running_in_session else "working"
        marks_before = len(self.platform.marks)

        async def _do() -> None:
            rev = 1
            if queued and not already_running_on_post:
                await self.service.report_item(
                    AGENT,
                    SESSION,
                    turn_id=turn_id,
                    item_id="turn",
                    kind="turn",
                    revision=rev,
                    status="queued",
                    title="",
                    text="",
                    command_id=f"cmd-{turn_id}",
                    room_id=self.bridged.room_id,
                    thread_id=event_id,
                    message_id=event_id,
                    occurred_at=datetime.now(UTC),
                    usage=[],
                    subagent=False,
                    delivery=None,
                )
                await self.platform.wait_until(
                    lambda: any(
                        p == post_id and m == expected_queued_mark and on is True
                        for p, m, on in self.platform.marks[marks_before:]
                    ),
                )
                rev = 2
            await self.service.report_item(
                AGENT,
                SESSION,
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=rev,
                status="running",
                title="",
                text="",
                command_id=f"cmd-{turn_id}",
                room_id=self.bridged.room_id,
                thread_id=event_id,
                message_id=event_id,
                occurred_at=datetime.now(UTC),
                usage=[],
                subagent=False,
                delivery=None,
            )
            await self.platform.wait_until(
                lambda: (
                    len(self._turn_draws(turn_id)) >= 1
                    and len(self.platform.marks) > marks_before
                ),
            )

        self.run(_do())
        draws = self._turn_draws(turn_id)
        assert draws[0].call == "post_rich"
        assert draws[0].thread_ref == post_id
        self.turns[turn_id] = TurnModel(
            turn_id=turn_id,
            asking_event_id=event_id,
            asking_post_id=post_id,
            status="running",
            revision=2 if (queued and not already_running_on_post) else 1,
            post_ref=draws[0].ref,
        )
        COVERAGE["started turn"] += 1
        if already_running_on_post:
            COVERAGE["shared mark second turn"] += 1

    @rule(turn_id=st.sampled_from(TURN_IDS))
    def report_tool_step(self, turn_id: str) -> None:
        turn = self.turns.get(turn_id)
        if turn is None or turn.status != "running" or turn.step_count >= 3:
            return
        turn.step_count += 1
        item_id = f"tool-{turn.step_count}"
        before = len(self._turn_draws(turn_id))

        async def _do() -> None:
            await self.service.report_item(
                AGENT,
                SESSION,
                turn_id=turn_id,
                item_id=item_id,
                kind="tool-activity",
                revision=1,
                status="in-progress",
                title=f"Ran step {turn.step_count}",
                text="",
                command_id=None,
                room_id=self.bridged.room_id,
                thread_id=turn.asking_event_id,
                message_id=turn.asking_event_id,
                occurred_at=datetime.now(UTC),
                usage=[],
                subagent=False,
                delivery=None,
            )
            await self.platform.wait_until(
                lambda: len(self._turn_draws(turn_id)) > before,
            )

        self.run(_do())
        latest = self._turn_draws(turn_id)[-1]
        assert latest.call == "update_rich"
        assert latest.ref == turn.post_ref
        COVERAGE["updated tool step"] += 1

    @rule(turn_id=st.sampled_from(TURN_IDS))
    def steer_message(self, turn_id: str) -> None:
        turn = self.turns.get(turn_id)
        if turn is None or turn.status != "running" or turn.steered_post_id is not None:
            return
        steered_event, steered_post = STEERED_BY_TURN[turn_id]

        async def _do() -> None:
            await self.service.report_item(
                AGENT,
                SESSION,
                turn_id=turn_id,
                item_id=f"user-{steered_event}",
                kind="user-message",
                revision=1,
                status="completed",
                title="",
                text="Please use the other file",
                command_id=None,
                room_id=self.bridged.room_id,
                thread_id=turn.asking_event_id,
                message_id=steered_event,
                occurred_at=datetime.now(UTC),
                usage=[],
                subagent=False,
                delivery="steered",
            )
            await self.platform.wait_until(
                lambda: (steered_post, "working", True) in self.platform.marks,
            )

        self.run(_do())
        turn.steered_event_id = steered_event
        turn.steered_post_id = steered_post
        COVERAGE["steered message marked"] += 1

    @rule(turn_id=st.sampled_from(TURN_IDS), outcome=st.sampled_from(TERMINAL_OUTCOMES))
    def finish_turn(self, turn_id: str, outcome: str) -> None:
        turn = self.turns.get(turn_id)
        if turn is None or turn.status != "running":
            return
        turn.revision += 1
        others_still_running = any(
            t.turn_id != turn_id for t in self._running_on_post(turn.asking_post_id)
        )
        marks_before = len(self.platform.marks)

        async def _do() -> None:
            await self.service.report_item(
                AGENT,
                SESSION,
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=turn.revision,
                status=outcome,
                title="",
                text="",
                command_id=f"cmd-{turn_id}",
                room_id=self.bridged.room_id,
                thread_id=turn.asking_event_id,
                message_id=turn.asking_event_id,
                occurred_at=datetime.now(UTC),
                usage=[],
                subagent=False,
                delivery=None,
            )
            await self.platform.wait_until(
                lambda: (
                    self._turn_draws(turn_id)[-1].content.turn.status == outcome
                    and (
                        outcome != "error"
                        or any(
                            isinstance(d.content, TurnActivity)
                            and d.content.turn.turn_id == turn_id
                            and d.content.error_summary
                            for d in self.platform.drawn
                        )
                    )
                    and (
                        others_still_running
                        or any(
                            p == turn.asking_post_id and on is False
                            for p, _, on in self.platform.marks[marks_before:]
                        )
                    )
                    and (
                        turn.steered_post_id is None
                        or (turn.steered_post_id, "working", False)
                        in self.platform.marks[marks_before:]
                    )
                ),
            )

        self.run(_do())
        turn.status = outcome
        latest = self._turn_draws(turn_id)[-1]
        assert latest.ref == turn.post_ref
        assert latest.content.interrupt_turn_id is None
        if outcome == "error":
            assert any(
                isinstance(d.content, TurnActivity)
                and d.content.turn.turn_id == turn_id
                and d.content.error_summary
                for d in self.platform.drawn
            )
        COVERAGE["finished turn"] += 1
        if not others_still_running:
            COVERAGE["cleared working mark"] += 1

    @rule(req_id=st.sampled_from(REQ_IDS), turn_id=st.sampled_from(TURN_IDS))
    def open_approval(self, req_id: str, turn_id: str) -> None:
        if req_id in self.requests:
            return
        turn = self.turns.get(turn_id)
        turn_is_running = turn is not None and turn.status == "running"

        async def _do() -> None:
            await self.service.open_approval(
                AGENT,
                SESSION,
                request_id=req_id,
                turn_id=turn_id,
                kind="approval",
                title=f"Approve {req_id}?",
                detail="Machine request",
                options=OPTIONS,
                questions=[],
                room_id=self.bridged.room_id,
                thread_id=turn.asking_event_id if turn is not None else None,
                expires_at=None,
            )
            await self.platform.wait_until(
                lambda: (
                    len(self._req_draws(req_id)) >= 1
                    and (
                        not turn_is_running
                        or self._turn_draws(turn_id)[-1].content.awaiting == "approval"
                    )
                ),
            )

        self.run(_do())
        draws = self._req_draws(req_id)
        assert draws[0].call == "post_rich"
        assert draws[0].content.request.state == "open"
        self.requests[req_id] = RequestModel(
            request_id=req_id,
            turn_id=turn_id,
            state="open",
            post_ref=draws[0].ref,
        )
        COVERAGE["opened approval"] += 1
        if turn_is_running:
            COVERAGE["turn awaiting approval"] += 1

    @rule(req_id=st.sampled_from(REQ_IDS))
    def answer_approval(self, req_id: str) -> None:
        req = self.requests.get(req_id)
        if req is None or req.state != "open":
            return
        before = len(self._req_draws(req_id))
        turn = self.turns.get(req.turn_id)
        other_open_on_turn = any(
            r.request_id != req_id and r.turn_id == req.turn_id and r.state == "open"
            for r in self.requests.values()
        )
        clears_awaiting = (
            turn is not None and turn.status == "running" and not other_open_on_turn
        )

        async def _do() -> None:
            await self.service.answer_approval(
                AGENT,
                SESSION,
                req_id,
                answer=pick("allow"),
                answerer=PlatformPerson(self.owner_person),
            )
            await self.platform.wait_until(
                lambda: (
                    len(self._req_draws(req_id)) > before
                    and self._req_draws(req_id)[-1].content.request.state == "resolved"
                    and (
                        not clears_awaiting
                        or self._turn_draws(req.turn_id)[-1].content.awaiting is None
                    )
                ),
            )

        self.run(_do())
        latest = self._req_draws(req_id)[-1]
        assert latest.call == "update_rich"
        assert latest.ref == req.post_ref
        req.state = "resolved"
        COVERAGE["answered approval"] += 1

    @rule(req_id=st.sampled_from(REQ_IDS))
    def close_approval(self, req_id: str) -> None:
        req = self.requests.get(req_id)
        if req is None or req.state != "open":
            return
        before = len(self._req_draws(req_id))
        turn = self.turns.get(req.turn_id)
        other_open_on_turn = any(
            r.request_id != req_id and r.turn_id == req.turn_id and r.state == "open"
            for r in self.requests.values()
        )
        clears_awaiting = (
            turn is not None and turn.status == "running" and not other_open_on_turn
        )

        async def _do() -> None:
            await self.service.close_approval(AGENT, SESSION, req_id)
            await self.platform.wait_until(
                lambda: (
                    len(self._req_draws(req_id)) > before
                    and self._req_draws(req_id)[-1].content.request.state == "closed"
                    and (
                        not clears_awaiting
                        or self._turn_draws(req.turn_id)[-1].content.awaiting is None
                    )
                ),
            )

        self.run(_do())
        latest = self._req_draws(req_id)[-1]
        assert latest.call == "update_rich"
        assert latest.ref == req.post_ref
        req.state = "closed"
        COVERAGE["closed approval"] += 1

    @rule()
    def restart_publisher(self) -> None:
        turns_with_requests = {r.turn_id for r in self.requests.values()}
        running_turn_ids = {
            tid for tid, t in self.turns.items() if t.status == "running"
        }
        running_draw_counts = {
            tid: len(self._turn_draws(tid)) for tid in running_turn_ids
        }
        ended_turn_ids = {
            tid
            for tid, t in self.turns.items()
            if t.status != "running" and tid not in turns_with_requests
        }
        ended_draw_counts = {tid: len(self._turn_draws(tid)) for tid in ended_turn_ids}

        async def _do() -> None:
            assert self.publisher is not None
            await self.publisher.stop()
            self._start_publisher()
            if running_turn_ids:
                await self.platform.wait_until(
                    lambda: all(
                        len(self._turn_draws(tid)) > running_draw_counts[tid]
                        for tid in running_turn_ids
                    )
                )
            else:
                await asyncio.sleep(0.15)

        self.run(_do())
        # Ended turns must NOT be redrawn on restart.
        for tid, prev_count in ended_draw_counts.items():
            assert len(self._turn_draws(tid)) == prev_count, (
                f"ended turn {tid} was redrawn after restart"
            )
        COVERAGE["restarted publisher"] += 1

    # ── Invariants ────────────────────────────────────────────────────────────

    @invariant()
    def posts_marks_and_db_match_model(self) -> None:
        # 1. Every turn has exactly one post_rich and all subsequent draws edit that ref.
        for tid, turn in self.turns.items():
            draws = self._turn_draws(tid)
            posts = [d for d in draws if d.call == "post_rich"]
            assert len(posts) == 1, f"turn {tid} posted {len(posts)} times"
            assert posts[0].ref == turn.post_ref
            assert all(d.ref == turn.post_ref for d in draws)

        # 2. Every approval request has exactly one post_rich and edits target that ref.
        for rid, req in self.requests.items():
            draws = self._req_draws(rid)
            posts = [d for d in draws if d.call == "post_rich"]
            assert len(posts) == 1, f"request {rid} posted {len(posts)} times"
            assert posts[0].ref == req.post_ref
            assert all(d.ref == req.post_ref for d in draws)

        # 3. Working mark on each asking message is ON iff at least one turn on it is running.
        for _, post_id in ASKED_MESSAGES:
            post_marks = [on for p, _, on in self.platform.marks if p == post_id]
            any_running = bool(self._running_on_post(post_id))
            if any_running:
                assert post_marks and post_marks[-1] is True, (
                    f"asking post {post_id} should be marked working: {post_marks}"
                )
            elif post_marks:
                assert post_marks[-1] is False, (
                    f"asking post {post_id} mark was not cleared: {post_marks}"
                )

        # 4. DB rows match posted refs.
        self.run(self._check_db())

    async def _check_db(self) -> None:
        assert self.publisher is not None
        async with self.factory() as db:
            turn_posts = {
                row.turn_id: row.external_post_id
                for row in (await db.execute(select(TurnStatusPost))).scalars().all()
            }
            req_posts = {
                row.request_id: row.external_post_id
                for row in (await db.execute(select(ApprovalRequestPost)))
                .scalars()
                .all()
            }
            steered_marks = {
                row.message_id: row.marked
                for row in (await db.execute(select(SteeredMessageMark)))
                .scalars()
                .all()
            }

        running_ids = {t.turn_id for t in self.turns.values() if t.status == "running"}
        for tid, turn in self.turns.items():
            assert turn_posts.get(tid) == turn.post_ref
            if turn.steered_event_id is not None and turn.steered_post_id is not None:
                assert steered_marks.get(turn.steered_event_id) is (
                    turn.status == "running"
                )
                assert (
                    self.platform.marks.count((turn.steered_post_id, "working", True))
                    == 1
                )
            if turn.post_ref is not None:
                expected_titles = [
                    f"Ran step {step}" for step in range(1, turn.step_count + 1)
                ]
                shown = await self.publisher.activity_shown_at(
                    self.bridged.channel_id, turn.post_ref
                )
                assert shown is not None and shown.turn.turn_id == tid
                assert [
                    item.title for item in shown.items if item.kind == "tool-activity"
                ] == expected_titles
                assert (
                    await self.publisher.stop_target("another-channel", turn.post_ref)
                    is None
                )
                assert (
                    await self.publisher.activity_shown_at(
                        "another-channel", turn.post_ref
                    )
                    is None
                )
                from_asked = await self.publisher.activity_shown_at(
                    self.bridged.channel_id, turn.asking_post_id
                )
                same_asked = {
                    other.turn_id: other
                    for other in self.turns.values()
                    if other.asking_post_id == turn.asking_post_id
                }
                assert from_asked is not None and from_asked.turn.turn_id in same_asked
                matched = same_asked[from_asked.turn.turn_id]
                assert [
                    item.title
                    for item in from_asked.items
                    if item.kind == "tool-activity"
                ] == [f"Ran step {step}" for step in range(1, matched.step_count + 1)]
                assert (
                    await self.publisher.activity_shown_at(
                        "another-channel", turn.asking_post_id
                    )
                    is None
                )
            if turn.status == "running" and turn.post_ref is not None:
                target = await self.publisher.stop_target(
                    self.bridged.channel_id, turn.post_ref
                )
                assert target is not None
                assert (target.agent_id, target.session_id, target.room_id) == (
                    AGENT,
                    SESSION,
                    self.bridged.room_id,
                )
                assert target.running_turn_id in running_ids
        assert (
            await self.publisher.stop_target(self.bridged.channel_id, "elsewhere")
            is None
        )
        assert (
            await self.publisher.activity_shown_at(self.bridged.channel_id, "elsewhere")
            is None
        )
        for rid, req in self.requests.items():
            assert req_posts.get(rid) == req.post_ref


def machine_on(postgres_url: str) -> type[SessionActivityMachine]:
    class BoundSessionActivityMachine(SessionActivityMachine):
        url = postgres_url

    return BoundSessionActivityMachine
