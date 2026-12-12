"""The usage snapshot against real Postgres.

These are the numbers that go in front of the business, so the tests are about
the definitions rather than about the plumbing: what counts as active, who
counts as a human, which room counts as one somebody made, and what a "turn"
between two participants actually is. A mock cannot check any of that — the
JSONB read behind the created-by split and the row-level-security fan-out all
only exist in the database.

Amplitude now counts people, rooms and agents itself from the events each
carries its own pseudonymised id on; what is left here is the one thing still
computed in the database — room activation, and whether a room was ever
used — read by the daily pass and by archive and delete.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.consumer import Consumer
from switch_core.db.models import Client, ClientRoom, Message, Room
from switch_core.messages.recorded_types import MEMBERSHIP_EVENT_TYPE
from switch_core.telemetry.snapshot import (
    SPOKEN_EVENT_TYPES,
    newly_active_rooms,
    normalise_actor_kind,
    normalise_channel_type,
    normalise_known_agent_type,
    normalise_platform,
    room_had_human_activity,
)

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)

TENANT_ZERO = "00000000-0000-0000-0000-000000000000"


async def _room(
    session: AsyncSession,
    *,
    created_by_kind: str | None = "user",
    created_at: datetime | None = None,
    archived: bool = False,
    bridge_id: str | None = None,
    channel_type: str = "channel_public",
) -> Room:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex[:10]}:test",
        name=f"room-{uuid.uuid4().hex[:6]}",
        description="a room",
        channel_type=channel_type,
        bridge_id=bridge_id,
        created_at=created_at or (NOW - timedelta(days=30)),
        archived_at=NOW if archived else None,
        metadata_=({"created_by_kind": created_by_kind} if created_by_kind else None),
    )
    session.add(room)
    await session.flush()
    return room


async def _client(session: AsyncSession, client_type: str) -> Client:
    client = Client(
        transport_user_id=f"@{client_type}-{uuid.uuid4().hex[:8]}:test",
        display_name=f"{client_type} client",
        type=client_type,
    )
    session.add(client)
    await session.flush()
    return client


async def _join(
    session: AsyncSession,
    client: Client,
    room: Room,
    *,
    when: datetime | None = None,
) -> None:
    """Pinned to the room's creation unless told otherwise: the column defaults
    to the database clock, which is later than `NOW`."""
    session.add(
        ClientRoom(
            client_id=client.id, room_id=room.id, joined_at=when or room.created_at
        )
    )
    await session.flush()


async def _say(
    session: AsyncSession,
    room: Room,
    sender: Client,
    *,
    seq: int,
    when: datetime | None = None,
) -> Message:
    message = Message(
        room_id=room.id,
        seq=seq,
        transport_event_id=f"$evt-{uuid.uuid4().hex}",
        sender_id=sender.transport_user_id,
        sender_client_id=sender.id,
        event_type="m.room.message",
        msgtype="m.text",
        body="hello",
        content={"body": "hello"},
        sent_at=when or (NOW - timedelta(hours=1)),
    )
    session.add(message)
    await session.flush()
    return message


async def _stored(
    session: AsyncSession,
    room: Room,
    sender: Client,
    *,
    seq: int,
    event_type: str,
    content: dict[str, object],
    when: datetime | None = None,
) -> None:
    """A row the transport writes that is not a chat message: an arrival, a
    tool-call report, a task transition. Every durable event gets one."""
    session.add(
        Message(
            room_id=room.id,
            seq=seq,
            transport_event_id=f"$evt-{uuid.uuid4().hex}",
            sender_id=sender.transport_user_id,
            sender_client_id=sender.id,
            event_type=event_type,
            msgtype=None,
            body=None,
            content=content,
            sent_at=when or (NOW - timedelta(hours=1)),
        )
    )
    await session.flush()


async def _arrive(
    session: AsyncSession,
    room: Room,
    client: Client,
    *,
    seq: int,
    when: datetime | None = None,
) -> None:
    """Join the room the way the transport does: a membership row and a
    message-log row, not only the former."""
    await _join(session, client, room)
    await _stored(
        session,
        room,
        client,
        seq=seq,
        event_type="m.room.member",
        content={"membership": "join", "displayname": client.display_name},
        when=when,
    )


class TestOnlyWhatSomeoneSaidCounts:
    """The message log holds every durable event, not only the conversation.
    An agent joining a room or reporting a tool call is not an agent message,
    and a person being added to a room is not that person using it."""

    async def test_a_person_added_to_a_room_is_not_active_in_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session)
            agent = await _client(session, "agent")
            human = await _client(session, "user")
            await _join(session, agent, room)
            await _arrive(session, room, human, seq=1)

            ever_active = await room_had_human_activity(session, TENANT_ZERO, room.id)

        assert ever_active is False

    async def test_a_person_added_to_a_room_does_not_activate_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=5))
            agent = await _client(session, "agent")
            human = await _client(session, "user")
            await _join(session, agent, room)
            await _arrive(session, room, human, seq=1, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert found == []

    async def test_a_room_activates_when_the_person_speaks_not_when_they_arrived(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Added before the window and speaking inside it is a room first used
        inside it. Read off the arrival, it would have looked already active
        and never been reported at all."""
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(days=2))
            agent = await _client(session, "agent")
            human = await _client(session, "user")
            await _join(session, agent, room)
            await _arrive(session, room, human, seq=1, when=NOW - timedelta(days=1))
            await _say(session, room, human, seq=2, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert len(found) == 1

    async def test_an_agent_that_arrived_and_left_still_makes_it_an_agent_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Deliberately not narrowed to what agents said: its arrival row is the
        durable record that an agent was there, which its membership is not
        once it is removed."""
        async with session_factory() as session:
            room = await _room(session)
            agent = await _client(session, "agent")
            human = await _client(session, "user")
            await _stored(
                session,
                room,
                agent,
                seq=1,
                event_type=MEMBERSHIP_EVENT_TYPE,
                content={"membership": "join", "displayname": "agent"},
            )
            await _say(session, room, human, seq=2)

            ever_active = await room_had_human_activity(session, TENANT_ZERO, room.id)

        assert ever_active is True


class TestNewlyActiveRooms:
    async def test_a_room_reports_when_a_person_first_speaks_in_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        created = NOW - timedelta(hours=5)
        async with session_factory() as session:
            room = await _room(session, created_at=created)
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, agent, room)
            await _say(session, room, human, seq=1, when=NOW - timedelta(hours=2))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert len(found) == 1
        assert found[0].seconds_since_room_created == 3 * 3600
        assert found[0].created_by_kind == "user"

    async def test_a_room_already_active_before_the_window_is_not_reported_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """What makes this once-per-room without storing anything: the room
        qualifies only if its *earliest* human message is inside the window."""
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(days=10))
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, agent, room)
            await _say(session, room, human, seq=1, when=NOW - timedelta(days=9))
            await _say(session, room, human, seq=2, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert found == []

    async def test_an_agent_only_room_never_becomes_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session)
            agent = await _client(session, "agent")
            await _say(session, room, agent, seq=1, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert found == []

    async def test_a_room_with_humans_and_no_agent_never_becomes_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The defect this predicate now shares with the room-count definition:
        two people talking with no agent in the room is not "using the
        product", so it must not surface here either, even though nobody has
        ever called this room active by that definition."""
        async with session_factory() as session:
            room = await _room(session)
            first = await _client(session, "user")
            second = await _client(session, "user")
            await _join(session, first, room)
            await _join(session, second, room)
            await _say(session, room, first, seq=1, when=NOW - timedelta(hours=2))
            await _say(session, room, second, seq=2, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert found == []

    async def test_backfilled_history_does_not_report_a_room_as_newly_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session)
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, agent, room)
            await _say(session, room, human, seq=-1, when=NOW - timedelta(hours=1))
            await session.commit()

        found = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert found == []

    async def test_a_person_who_spoke_before_any_agent_counts_once_one_arrives(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A bridged channel often has people in it before anyone adds an agent.
        The room becomes active when the agent arrives, and is reported in the
        window that covers that moment rather than never."""
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=10))
            human = await _client(session, "user")
            await _join(session, human, room)
            await _say(session, room, human, seq=1, when=NOW - timedelta(hours=6))
            await session.commit()

        before_the_agent = await newly_active_rooms(
            session_factory,
            since=NOW - timedelta(hours=8),
            now=NOW - timedelta(hours=5),
        )

        async with session_factory() as session:
            agent = await _client(session, "agent")
            await _join(session, agent, room, when=NOW - timedelta(hours=3))
            await session.commit()

        when_it_arrives = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=5), now=NOW
        )
        the_window_after = await newly_active_rooms(
            session_factory, since=NOW, now=NOW + timedelta(hours=5)
        )

        assert before_the_agent == []
        assert len(when_it_arrives) == 1
        assert when_it_arrives[0].first_active_at == NOW - timedelta(hours=3)
        assert when_it_arrives[0].seconds_since_room_created == 7 * 3600
        assert the_window_after == []


class TestRoomHadHumanActivity:
    async def test_it_reports_whether_a_person_ever_posted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            quiet = await _room(session)
            busy = await _room(session)
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, agent, busy)
            await _say(session, busy, human, seq=1)

            assert await room_had_human_activity(session, TENANT_ZERO, busy.id) is True
            assert (
                await room_had_human_activity(session, TENANT_ZERO, quiet.id) is False
            )

    async def test_a_room_with_no_agent_never_had_human_activity(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Same predicate newly_active_rooms uses: a person posting in a room
        with no agent is not the activity this telemetry means, so it must not
        make `room_deleted.was_ever_active` or `room_archived.was_ever_active`
        `True` either."""
        async with session_factory() as session:
            room = await _room(session)
            human = await _client(session, "user")
            await _join(session, human, room)
            await _say(session, room, human, seq=1)

            assert await room_had_human_activity(session, TENANT_ZERO, room.id) is False

    async def test_backfilled_history_is_not_human_activity(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session)
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, agent, room)
            await _say(session, room, human, seq=-1)

            assert await room_had_human_activity(session, TENANT_ZERO, room.id) is False


class TestTheTwoPathsAgreeOnActivity:
    """`newly_active_rooms` and `room_had_human_activity` used to answer "did a
    human use this room" differently from each other and from the snapshot's
    own counts — two required an agent in the room and two did not — so the
    same room could be active in one figure and never-active in another. They
    now share `_human_activity_conditions`; this pins that both agree on the
    same two rooms rather than exercising each in isolation."""

    async def test_both_agree_a_room_with_no_agent_is_not_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=5))
            first = await _client(session, "user")
            second = await _client(session, "user")
            await _join(session, first, room)
            await _join(session, second, room)
            await _say(session, room, first, seq=1, when=NOW - timedelta(hours=2))
            await _say(session, room, second, seq=2, when=NOW - timedelta(hours=1))
            await session.flush()

            was_ever_active = await room_had_human_activity(
                session, TENANT_ZERO, room.id
            )
            await session.commit()

        newly_active = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert was_ever_active is False
        assert newly_active == []

    async def test_both_agree_a_room_with_an_agent_is_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=5))
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, human, room)
            await _join(session, agent, room)
            await _say(session, room, human, seq=1, when=NOW - timedelta(hours=2))
            await session.flush()

            was_ever_active = await room_had_human_activity(
                session, TENANT_ZERO, room.id
            )
            await session.commit()

        newly_active = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert was_ever_active is True
        assert len(newly_active) == 1

    async def test_both_agree_a_room_keeps_its_history_when_its_agent_leaves(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Membership is only who is in the room now. A room archived after its
        agent was removed was still used, and the agent's replies say so."""
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=5))
            human = await _client(session, "user")
            agent = await _client(session, "agent")
            await _join(session, human, room)
            await _join(session, agent, room)
            await _say(session, room, human, seq=1, when=NOW - timedelta(hours=2))
            await _say(session, room, agent, seq=2, when=NOW - timedelta(minutes=90))
            await session.execute(
                delete(ClientRoom).where(
                    ClientRoom.room_id == room.id, ClientRoom.client_id == agent.id
                )
            )
            await session.flush()

            was_ever_active = await room_had_human_activity(
                session, TENANT_ZERO, room.id
            )
            await session.commit()

        newly_active = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert was_ever_active is True
        assert len(newly_active) == 1
        assert newly_active[0].first_active_at == NOW - timedelta(minutes=90)


class TestASwitchConsoleChat:
    """A room used only from Switch Console chat, through a person's `member`
    client. It becomes active and reads as ever active, the same as any other
    room; the snapshot's released gauges keep their definition, which counts
    people on messaging platforms only."""

    async def test_it_becomes_active_and_was_ever_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(
                session, created_at=NOW - timedelta(hours=5), channel_type="direct"
            )
            person = await _client(session, "member")
            agent = await _client(session, "agent")
            await _join(session, person, room)
            await _join(session, agent, room)
            await _say(session, room, person, seq=1, when=NOW - timedelta(hours=2))
            await session.flush()

            was_ever_active = await room_had_human_activity(
                session, TENANT_ZERO, room.id
            )
            await session.commit()

        newly_active = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert was_ever_active is True
        assert len(newly_active) == 1
        assert newly_active[0].first_active_at == NOW - timedelta(hours=2)
        assert newly_active[0].channel_type == "direct"

    async def test_a_chat_with_no_agent_is_not_active(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, created_at=NOW - timedelta(hours=5))
            first = await _client(session, "member")
            second = await _client(session, "member")
            await _join(session, first, room)
            await _join(session, second, room)
            await _say(session, room, first, seq=1, when=NOW - timedelta(hours=2))
            await _say(session, room, second, seq=2, when=NOW - timedelta(hours=1))
            await session.flush()

            was_ever_active = await room_had_human_activity(
                session, TENANT_ZERO, room.id
            )
            await session.commit()

        newly_active = await newly_active_rooms(
            session_factory, since=NOW - timedelta(hours=4), now=NOW
        )

        assert was_ever_active is False
        assert newly_active == []


class TestNormalising:
    def test_the_pre_rename_channel_type_is_mapped(self) -> None:
        """`group` predates the catalogue's vocabulary; passing it through
        would raise at emission and take a room creation down with it."""
        assert normalise_channel_type("group") == "channel_private"
        assert normalise_channel_type("channel") == "channel_public"
        assert normalise_channel_type("channel_public") == "channel_public"
        assert normalise_channel_type(None) == "none"
        assert normalise_channel_type("something-new") == "none"

    def test_an_unregistered_platform_is_unknown_and_no_bridge_is_none(self) -> None:
        """`none` is reserved for a room with no bridge; a bridge on a platform
        this build has not registered is still a bridge."""
        assert normalise_platform("slack") == "slack"
        assert normalise_platform(None) == "none"
        assert normalise_platform("unregistered_platform") == "unknown"

    def test_a_runtime_switch_does_not_know_becomes_other(self) -> None:
        assert normalise_known_agent_type({"known_agent_type": "codex"}) == "codex"
        assert normalise_known_agent_type({"known_agent_type": "cursor"}) == "cursor"
        assert normalise_known_agent_type({"known_agent_type": "junie"}) == "junie"
        assert normalise_known_agent_type({"known_agent_type": "zed"}) == "other"
        assert normalise_known_agent_type({}) == "none"
        assert normalise_known_agent_type(None) == "none"


class TestNormaliseActorKind:
    def test_an_unstamped_room_reads_as_user(self) -> None:
        assert normalise_actor_kind(None) == "user"

    def test_the_three_kinds_pass_through(self) -> None:
        assert normalise_actor_kind("user") == "user"
        assert normalise_actor_kind("agent") == "agent"
        assert normalise_actor_kind("system") == "system"

    def test_an_unknown_kind_reads_as_system_rather_than_raising(self) -> None:
        """A later kind added without touching this file must not be able to
        fail a room creation at the point of emission."""
        assert normalise_actor_kind("imported") == "system"


# Stored in the message log, and not something a participant said.
NOT_SPOKEN = frozenset(
    {
        MEMBERSHIP_EVENT_TYPE,  # an arrival
        "com.switch.report.tool_call",  # measurements of a run
        "com.switch.report.llm_call",
        "com.switch.agent.runtime_state",  # presence; never stored
    }
)


def test_every_event_type_is_decided_spoken_or_not() -> None:
    """A new room event type lands in the message log by default. Undecided,
    it would either inflate the message counts or be silently left out of
    them; this makes whoever adds one say which."""
    known = set(Consumer._EVENT_DISPATCH) | {"m.room.message", MEMBERSHIP_EVENT_TYPE}
    spoken = set(SPOKEN_EVENT_TYPES)

    assert not (known - spoken - NOT_SPOKEN), (
        "Decide whether these count as something a participant said, in "
        "SPOKEN_EVENT_TYPES in telemetry/snapshot.py or NOT_SPOKEN here: "
        f"{sorted(known - spoken - NOT_SPOKEN)}"
    )
    assert not (spoken & NOT_SPOKEN)
    assert not (NOT_SPOKEN - known), (
        f"No longer an event type: {sorted(NOT_SPOKEN - known)}"
    )
