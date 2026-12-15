"""`!usage`: an agent's account of its session in a room, read from the turn
rows its host reported."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.commands import COMMANDS_BY_NAME
from switch_core.db.models import AgentSessionActivityItem, Room, User
from switch_core.session_activity.usage_report import (
    NO_TURNS,
    describe_usage,
    token_count,
    usage_report,
)
from switch_core.transport import RoomRef
from tests.switch_core.gateway.agent_route_harness import add_agent

TENANT = "00000000-0000-0000-0000-000000000000"

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


def _row(
    turn_id: str,
    item_id: str = "turn",
    *,
    kind: str = "turn",
    status: str = "completed",
    minutes_ago: float,
    lasted: float = 1,
    session_id: str = "s1",
    room_id: str | None = None,
    agent_id: str = "a1",
    used: int | None = None,
    window: int | None = None,
    compactions: list[dict] | None = None,
) -> AgentSessionActivityItem:
    started = NOW - timedelta(minutes=minutes_ago)
    return AgentSessionActivityItem(
        agent_id=agent_id,
        session_id=session_id,
        turn_id=turn_id,
        item_id=item_id,
        kind=kind,
        subagent=False,
        revision=1,
        status=status,
        title="",
        text="",
        room_id=room_id,
        context_used_tokens=used,
        context_window_tokens=window,
        compactions=compactions,
        occurred_at=started,
        created_at=started,
        updated_at=started + timedelta(minutes=lasted),
    )


def test_it_says_how_full_the_context_is_what_compacted_and_the_last_turn() -> None:
    first = _row(
        "t1",
        minutes_ago=125,
        used=190_000,
        window=200_000,
        compactions=[
            {"trigger": "auto", "tokens_before": 199_000, "tokens_after": 30_000}
        ],
    )
    last = _row("t2", minutes_ago=6, lasted=2, used=82_000, window=200_000)
    tool = _row(
        "t2", "call-1", kind="tool-activity", minutes_ago=5.5, status="completed"
    )
    assert describe_usage([last, first], [last, tool], NOW) == (
        "**Context:** 82k of 200k tokens (41% full), as my turn 4 minutes ago "
        "left it.\n"
        "**Compacted:** last 2 hours ago, by my provider (199k → 30k).\n"
        "**Last turn:** 4 minutes ago. Worked for 1m 30s. 1 tool call."
    )


def test_a_running_turn_reports_the_context_the_last_ended_one_left() -> None:
    ended = _row(
        "t1",
        minutes_ago=30,
        used=950,
        window=None,
        compactions=[
            {"trigger": "auto", "tokens_before": None, "tokens_after": None},
            {"trigger": "manual", "tokens_before": 20_000, "tokens_after": 4_000},
        ],
    )
    running = _row("t2", status="running", minutes_ago=3)
    assert describe_usage([running, ended], [running], NOW) == (
        "**Context:** 950 tokens, as my turn 29 minutes ago left it.\n"
        "**Compacted:** last 29 minutes ago, on request (20k → 4k).\n"
        "**Last turn:** working now, for 3m 0s so far."
    )


def test_a_provider_that_reports_nothing_says_so() -> None:
    only = _row("t1", minutes_ago=0.5, lasted=0.1)
    assert describe_usage([only], [only], NOW) == (
        "**Context:** my provider hasn't said how full it is.\n"
        "**Compacted:** not recently.\n"
        "**Last turn:** just now. Worked for 6s."
    )


def test_an_early_compaction_says_it_was_past_the_threshold() -> None:
    turn = _row(
        "t1",
        minutes_ago=10,
        used=72_000,
        window=200_000,
        compactions=[
            {"trigger": "early", "tokens_before": 85_000, "tokens_after": 72_000}
        ],
    )
    assert (
        "**Compacted:** last 9 minutes ago, early, past my compaction threshold "
        "(85k → 72k)."
    ) in describe_usage([turn], [turn], NOW)


def test_token_counts_read_at_a_glance() -> None:
    assert [token_count(n) for n in (0, 999, 1_000, 12_400, 999_499, 999_500)] == [
        "0",
        "999",
        "1k",
        "12k",
        "999k",
        "1M",
    ]
    assert token_count(1_250_000) == "1.2M"


async def test_it_reads_the_agents_newest_turns_in_the_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = User(name="owner", email="owner@example.invalid", role="user")
        session.add(owner)
        await session.flush()
        agent = await add_agent(session, name="helper", owner_id=owner.id)
        here, elsewhere = (
            Room(
                transport_room_id=f"!{n}:test",
                name=n,
                description="",
                owner_id=owner.id,
            )
            for n in ("here", "elsewhere")
        )
        session.add_all([here, elsewhere])
        await session.flush()
        assert await usage_report(session, agent.id, here.id, NOW) == NO_TURNS
        session.add_all(
            [
                _row(
                    "old",
                    minutes_ago=90,
                    room_id=here.id,
                    agent_id=agent.id,
                    used=150_000,
                    window=200_000,
                    compactions=[
                        {
                            "trigger": "auto",
                            "tokens_before": 190_000,
                            "tokens_after": 150_000,
                        }
                    ],
                ),
                _row(
                    "t1",
                    minutes_ago=20,
                    room_id=here.id,
                    agent_id=agent.id,
                    used=12_000,
                    window=200_000,
                ),
                _row(
                    "other",
                    minutes_ago=5,
                    room_id=elsewhere.id,
                    agent_id=agent.id,
                    used=99_000,
                    window=200_000,
                    compactions=[
                        {"trigger": "manual", "tokens_before": 1, "tokens_after": 1}
                    ],
                ),
            ]
        )
        await session.flush()
        report = await usage_report(session, agent.id, here.id, NOW)
    assert report == (
        "**Context:** 12k of 200k tokens (6% full), as my turn 19 minutes ago "
        "left it.\n"
        "**Compacted:** last 1 hour ago, by my provider (190k → 150k).\n"
        "**Last turn:** 19 minutes ago. Worked for 1m 0s."
    )


async def test_usage_answers_for_the_room_the_command_came_from_in_its_thread(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = User(name="owner", email="owner@example.invalid", role="user")
        session.add(owner)
        await session.flush()
        agent = await add_agent(session, name="helper", owner_id=owner.id)
        room = Room(
            transport_room_id="!usage:test", name="r", description="", owner_id=owner.id
        )
        session.add(room)
        await session.flush()
        session.add(
            _row(
                "t1",
                minutes_ago=5,
                room_id=room.id,
                agent_id=agent.id,
                used=50_000,
                window=200_000,
            )
        )
        await session.commit()

    replies: list[tuple[str, str, str | None]] = []

    async def resolve_room_meta(transport_room_id: str) -> object:
        assert transport_room_id == room.transport_room_id
        return SimpleNamespace(room_id=room.id)

    async def reply_command(room_id: str, body: str, **kwargs: object) -> None:
        replies.append((room_id, body, kwargs["thread_root_id"]))  # type: ignore[arg-type]

    client = SimpleNamespace(
        session_factory=session_factory,
        tenant_id=TENANT,
        agent=agent,
        _resolve_room_meta=resolve_room_meta,
        reply_command=reply_command,
    )
    usage = COMMANDS_BY_NAME["usage"]
    assert not usage.admin_owned and usage.handler is not None
    assert [arg.required for arg in usage.args_spec] == [False]
    await usage.handler(
        client,  # type: ignore[arg-type]
        RoomRef(room_id=room.transport_room_id),
        SimpleNamespace(thread_id="$cmd", args="@helper"),  # type: ignore[arg-type]
        False,
    )
    [(where, body, thread)] = replies
    assert (where, thread) == (room.transport_room_id, "$cmd")
    assert body.startswith("**Context:** 50k of 200k tokens (25% full)")
