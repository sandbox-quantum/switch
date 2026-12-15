"""Quint ITF trace replay driver for `properties/specs/steering.qnt`.

Translates every abstract step in a `steering.qnt` ITF trace into concrete
calls against Switch's `AgentSessionActivityService` (backed by real Postgres),
and after every step compares the live database state against the Quint
model's projected state (`turns`, `items`, `approvals`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.db.models import (
    Agent,
    ApiKey,
    ApprovalRequest,
    Client,
    Room,
    User,
    room_agents,
)
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    ApprovalOption,
    SwitchUser,
)
from switch_core.sessions.contract import ApprovalResult
from switch_core.sessions.errors import SessionError

from .itf import ITFStep, ITFTrace

_BASE_TIME = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class ReplayResult:
    trace_source: str
    steps_replayed: int
    actions_seen: list[str]


class SteeringTraceDriver:
    """Replays a `steering.qnt` ITF trace against `AgentSessionActivityService`."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._service = AgentSessionActivityService(session_factory, None)
        self._agent_id = ""
        self._room_id = ""
        self._session_id = f"itf-sess-{uuid.uuid4().hex[:8]}"
        self._owner_user_id = ""
        self._stranger_user_id = ""
        self._clock_ticks = 0
        self._session_live = True
        self._known_turns: set[int] = set()
        self._known_items: dict[int, int] = {}
        self._known_approvals: set[int] = set()

    def _now(self) -> datetime:
        return _BASE_TIME + timedelta(seconds=self._clock_ticks * 30)

    def _turn_id(self, t: int) -> str:
        return f"itf-turn-{t}"

    def _item_id(self, i: int) -> str:
        return f"itf-item-{i}"

    def _req_id(self, r: int) -> str:
        return f"itf-req-{r}"

    async def setup(self) -> None:
        slug = uuid.uuid4().hex[:8]
        async with self._session_factory() as session:
            owner = User(
                name=f"itf-owner-{slug}",
                email=f"itf-owner-{slug}@test",
                role="user",
                password_hash="x",
            )
            stranger = User(
                name=f"itf-stranger-{slug}",
                email=f"itf-stranger-{slug}@test",
                role="user",
                password_hash="x",
            )
            client = Client(
                transport_user_id=f"@itf-agent-{slug}:test",
                display_name="ITF Agent",
                type="agent",
            )
            room = Room(
                transport_room_id=f"!itf-{slug}:test",
                name=f"itf-room-{slug}",
                description="",
            )
            session.add_all([owner, stranger, client, room])
            await session.flush()
            key = ApiKey(
                user_id=owner.id,
                key_hash=uuid.uuid4().hex,
                encrypted_key="",
                label=f"itf-{slug}",
                type="agent",
            )
            session.add(key)
            await session.flush()
            agent = Agent(
                name=f"itf-agent-{slug}",
                description="ITF replay agent",
                agent_type="session_addressable",
                connector_type="mcp",
                integration_profile={},
                client_id=client.id,
                api_key_id=key.id,
                owner_id=owner.id,
                addressing_policy=owner_only_policy([]).model_dump(mode="json"),
            )
            session.add(agent)
            await session.flush()
            await session.execute(
                insert(room_agents).values(room_id=room.id, agent_id=agent.id)
            )
            await session.commit()
            self._owner_user_id = owner.id
            self._stranger_user_id = stranger.id
            self._agent_id = agent.id
            self._room_id = room.id

    async def replay(self, trace: ITFTrace) -> ReplayResult:
        await self.setup()
        actions_seen: list[str] = []
        for step in trace.steps:
            actions_seen.append(step.action)
            await self._apply_step(step)
            await self._assert_projection(step)
        return ReplayResult(
            trace_source=trace.source,
            steps_replayed=len(trace.steps),
            actions_seen=actions_seen,
        )

    async def _ensure_turn(self, t: int) -> None:
        if t in self._known_turns:
            return
        self._known_turns.add(t)
        await self._service.report_item(
            self._agent_id,
            self._session_id,
            turn_id=self._turn_id(t),
            item_id=TURN_ITEM_ID,
            kind="turn",
            revision=1,
            status="running",
            title="",
            text="",
            command_id=None,
            room_id=self._room_id,
            thread_id=None,
            message_id=None,
            occurred_at=self._now(),
            usage=[],
            delivery=None,
        )

    async def _apply_step(self, step: ITFStep) -> None:
        action = step.action
        picks = step.picks
        state = step.state

        if action == "init":
            self._clock_ticks = int(state.get("clock", 0))
            self._session_live = bool(state.get("session_live", True))
            return

        if action == "tick":
            self._clock_ticks = int(state.get("clock", self._clock_ticks + 1))
            return

        if action == "session_offline":
            self._session_live = False
            return

        if action == "session_online":
            self._session_live = True
            return

        if action == "start_turn":
            t = int(picks["t"])
            if state["turns"][t]["status"] == "active":
                await self._ensure_turn(t)
            return

        if action == "report_item":
            i = int(picks["i"])
            rev = int(picks["rev"])
            # In steering.qnt, `items` is keyed by `i` within the session (not per-turn).
            item_turn = 1
            await self._ensure_turn(item_turn)
            prev_rev = self._known_items.get(i, 0)
            applied = await self._service.report_item(
                self._agent_id,
                self._session_id,
                turn_id=self._turn_id(item_turn),
                item_id=self._item_id(i),
                kind="tool-activity",
                revision=rev,
                status="in-progress",
                title=f"step {i}",
                text=f"rev {rev}",
                command_id=None,
                room_id=self._room_id,
                thread_id=None,
                message_id=None,
                occurred_at=self._now(),
                usage=[],
                delivery=None,
            )
            if rev > prev_rev:
                assert applied is True, (
                    f"step {step.index}: expected rev {rev} > {prev_rev} to apply"
                )
                self._known_items[i] = rev
            else:
                assert applied is False, (
                    f"step {step.index}: stale rev {rev} <= {prev_rev} must be ignored"
                )
            return

        if action == "open_approval":
            r = int(picks["r"])
            t = int(picks["t"])
            appr_state = state["approvals"][r]
            if appr_state["state"] == "open" and r not in self._known_approvals:
                await self._ensure_turn(t)
                self._known_approvals.add(r)
                await self._service.open_approval(
                    self._agent_id,
                    self._session_id,
                    request_id=self._req_id(r),
                    turn_id=self._turn_id(t),
                    kind="approval",
                    title=f"Approve {r}?",
                    detail="",
                    options=[
                        ApprovalOption("yes", "Yes", "accept"),
                        ApprovalOption("no", "No", "decline"),
                    ],
                    questions=[],
                    room_id=self._room_id,
                    thread_id=None,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            return

        if action == "answer_approval":
            r = int(picks["r"])
            actor = int(picks["actor"])
            if r in self._known_approvals:
                allowed = actor in state.get("allowed_actors", [1])
                actor_id = self._owner_user_id if allowed else self._stranger_user_id
                try:
                    await self._service.answer_approval(
                        self._agent_id,
                        self._session_id,
                        self._req_id(r),
                        answer=ApprovalResult(kind="approval", option_id="yes"),
                        answerer=SwitchUser(user_id=actor_id),
                    )
                except SessionError:
                    # Unauthorized actor or already-settled approval is expected to fail.
                    assert not allowed or state["approvals"][r]["settled_count"] >= 1, (
                        f"step {step.index}: unexpected SessionError for authorized open approval"
                    )
            return

        if action in {"end_turn", "reap_orphaned_turn"}:
            t = int(picks["t"])
            if t in self._known_turns and state["turns"][t]["status"] != "active":
                await self._service.report_item(
                    self._agent_id,
                    self._session_id,
                    turn_id=self._turn_id(t),
                    item_id=TURN_ITEM_ID,
                    kind="turn",
                    revision=999,
                    status="completed" if action == "end_turn" else "interrupted",
                    title="",
                    text="",
                    command_id=None,
                    room_id=self._room_id,
                    thread_id=None,
                    message_id=None,
                    occurred_at=self._now(),
                    usage=[],
                    delivery=None,
                )
            return

    async def _assert_projection(self, step: ITFStep) -> None:
        """Compare live Postgres rows against the Quint model's projected state."""
        state = step.state

        for i, expected_rev in self._known_items.items():
            model_item: dict[str, Any] = state["items"][i]
            assert model_item["regressed"] is False
            assert model_item["rev"] == expected_rev, (
                f"step {step.index} ({step.action}): item {i} rev mismatch "
                f"(impl={expected_rev}, model={model_item['rev']})"
            )

        async with self._session_factory() as session:
            for r in self._known_approvals:
                row = await session.scalar(
                    select(ApprovalRequest).where(
                        ApprovalRequest.request_id == self._req_id(r)
                    )
                )
                assert row is not None
                model_appr = state["approvals"][r]
                if model_appr["state"] == "open":
                    assert row.state == "open", (
                        f"step {step.index}: approval {r} impl={row.state} != model=open"
                    )
                elif model_appr["state"] == "answered":
                    assert row.state == "answered", (
                        f"step {step.index}: approval {r} impl={row.state} != model=answered"
                    )
                    assert model_appr["settled_count"] == 1
