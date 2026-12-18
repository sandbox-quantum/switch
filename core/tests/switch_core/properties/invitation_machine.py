"""A Hypothesis state machine over a channel joined by invitation only, on two
processes sharing Postgres (`bridge.invite-only-admits-the-invited`).

One bridge on a platform like WhatsApp, whose groups nobody can be put in: a
person added to the room is sent the group's invite link, asks to join, and
the bridge approves or rejects the request. One room bound to one group, run
by two switch-core processes as `main` runs them (`bridge_processes.py`). The
platform's webhooks reach either process, as Meta's do.

A step adds someone to the room, or two people at once from both processes,
has someone ask to join, leave on their own or be taken out of the room by
Switch, lets four days pass, or lines the room up with the group as the
holder does every hour. The people are four members of the workspace who
linked their chat accounts (one of them linked after the processes started,
so neither has seen them) and one stranger who did not.

What is checked:

- A request to join is approved exactly when the person was invited, has not
  let the invitation lapse, was not taken out after joining, and is linked to
  a member of the workspace; everything else is rejected.
- Adding someone Switch took out after they joined is refused, as WhatsApp
  never lets them back in by link, and so is adding someone not linked, and
  a ninth person (a fourth here) to a full group, even when two are added
  at once for its last place. Someone added is sent the way in once, unless
  they are in the group already.
- The room holds exactly the people invited or joined and not since gone:
  someone who leaves or is taken out leaves the room, whichever process
  hears of it, and someone whose invitation lapsed leaves it at the next
  line-up, while someone invited and not yet joined stays.

Fixed scenarios beside the machine walk a room whose group is still being
made: people added to it while it moves onto the group are each sent the way
in once, on the group.

Time is moved without sleeping: every invitation's expiry is made older, which
is all a lapse reads.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.invitations import INVITATION_LIFETIME
from switch_core.bridges.collaboration.models import (
    ChannelMembers,
    ChannelType,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundJoinRequest,
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
)
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    TenantMember,
    User,
)
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomService
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.switch_core.bridges.collaboration.bridge_processes import (
    TIMEOUT,
    Chat,
    ChatConfig,
    Platform,
    Process,
    process_on,
)

GROUP_CHAT = "groupchat"
GROUP = "G1"
PENDING = "pending:"
LIMIT = 3
TICK = timedelta(days=4)
LINKED = ("ana", "ben", "cy", "dee")
# Linked once both processes are running, as through the lobby on one of
# them, so neither has them among the people it loaded at start.
LINKED_LATER = "dee"
STRANGER = "sam"
PEOPLE = (*LINKED, STRANGER)

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "an invited person let in",
    "a stranger turned away",
    "a member never invited turned away",
    "a person taken out after joining turned away",
    "a lapsed invitation turned away",
    "an invitation refused: taken out before",
    "an invitation refused: not linked",
    "an invitation refused: the group is full",
    "two added at once for the last place",
    "a lapsed invitee taken out by the line-up",
    "an invitee still waiting kept by the line-up",
    "a leave heard by the process that did not add them",
    "a request heard by the quiet copy",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


def platform_id(name: str) -> str:
    return f"US.{name}"


class GroupPlatform(Platform):
    """The messaging service: who is in the group, and what it was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.participants: set[str] = set()
        self.invites: list[str] = []
        # (channel, person) for every way in sent, to any channel.
        self.sent: list[tuple[str, str]] = []
        self.answers: list[tuple[str, bool]] = []
        self.removals: list[str] = []


class GroupChat(Chat):
    """A platform like WhatsApp: people join a group by invitation only."""

    display_name: ClassVar[str] = "Group Chat"
    adds_people_by_invitation: ClassVar[bool] = True
    channel_member_limit: ClassVar[int | None] = LIMIT
    makes_rooms_for_unknown_channels: ClassVar[bool] = False
    platform: ClassVar[GroupPlatform]

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        await super().start(
            on_message, on_command, on_agent_joined, on_user_joined, on_app_joined
        )
        self._on_user_joined = on_user_joined

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        return "channel_private"

    async def add_users_to_channel(
        self, channel_id: str, user_names: list[str], user_external_ids: list[str]
    ) -> list[str]:
        # As WhatsApp: a group still being made sends nothing and fails nobody.
        if channel_id.startswith(PENDING):
            return []
        self.platform.sent.extend((channel_id, p) for p in user_external_ids)
        if channel_id == GROUP:
            self.platform.invites.extend(user_external_ids)
        return []

    async def answer_join_requests(
        self, channel_id: str, *, approve: list[str], reject: list[str]
    ) -> dict[str, str]:
        self.platform.answers.extend((ref, True) for ref in approve)
        self.platform.answers.extend((ref, False) for ref in reject)
        return {}

    async def pending_join_requests(self, channel_id: str) -> list[InboundJoinRequest]:
        return []

    async def remove_users_from_channel(
        self, channel_id: str, user_external_ids: list[str]
    ) -> list[str]:
        self.platform.removals.extend(user_external_ids)
        return []

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        return ChannelMembers(
            members={person: "" for person in self.platform.participants},
            complete=True,
        )

    async def hear_join_request(self, request: InboundJoinRequest) -> None:
        await self.report_join_request(request)

    async def hear_join(self, external_user_id: str, name: str) -> None:
        assert self._on_user_joined is not None
        await self._on_user_joined(
            InboundUserJoin(
                channel_id=GROUP,
                channel_type="channel_private",
                external_user_id=external_user_id,
                external_username=name,
            )
        )

    async def hear_leave(self, external_user_id: str, removed_by: str | None) -> None:
        await self._user_left(
            InboundUserLeave(
                channel_id=GROUP,
                external_user_id=external_user_id,
                removed_by_name=removed_by,
            )
        )


@dataclass
class Person:
    """What should be true of one person, as the machine's model."""

    name: str
    linked: bool
    # "none", "invited", "joined" or "taken out" (taken out after joining).
    standing: str = "none"
    # Days from now the invitation lapses, while invited.
    expires_in: timedelta = timedelta(0)
    in_room: bool = False
    # Which processes have seen them (loaded them at start, or added them).
    seen_by: frozenset[int] = frozenset()

    @property
    def id(self) -> str:
        return platform_id(self.name)

    @property
    def lapsed(self) -> bool:
        return self.standing == "invited" and self.expires_in <= timedelta(0)

    def may_join(self) -> bool:
        if not self.linked:
            return False
        return self.standing == "invited" and not self.lapsed


class InvitationMachine(RuleBasedStateMachine):
    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._scope = tenant_scope(TENANT_ZERO_ID)
        self._scope.__enter__()
        self.engine = create_async_engine(self.url)
        self.platform = GroupPlatform()
        self._platform_before = getattr(GroupChat, "platform", None)
        GroupChat.platform = self.platform
        self.processes: list[Process] = []
        self.people = {name: Person(name, linked=name in LINKED) for name in PEOPLE}
        self.requests = 0
        try:
            self.run(self._set_up())
        except BaseException:
            self._release()
            raise

    def run(self, coroutine: Any) -> Any:
        return self.loop.run_until_complete(coroutine)

    async def _set_up(self) -> None:
        await empty_the_database(self.engine)
        self.session_factory = create_session_factory(self.engine)
        await self._seed()
        for name in PEOPLE:
            if name != LINKED_LATER:
                await self._person_row(name, linked=self.people[name].linked)
        for number in range(2):
            process = await process_on(self.url, self.session_factory)
            process.bridges.register_adapter(GROUP_CHAT, GroupChat, ChatConfig)
            self.processes.append(process)
            await process.boot()
        for process in self.processes:
            await process.ownership.balance()
        for process in self.processes:
            await process.settled()
        await self._until(
            lambda: (
                len(self.platform.listening) == 1
                and all(p.bridges.is_connected(self.bridge_id) for p in self.processes)
            ),
            "one copy of the bridge to listen and both to be up",
        )
        await self._person_row(LINKED_LATER, linked=True)
        for name in PEOPLE:
            if name != LINKED_LATER:
                self.people[name].seen_by = frozenset({0, 1})

    async def _seed(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        async with self.session_factory() as session:
            bridge_client = Client(
                transport_user_id=f"@switch-bridge-{suffix}:test",
                display_name="bridge",
                type="bridge",
            )
            session.add(bridge_client)
            await session.flush()
            row = CollaborationBridge(
                type=GROUP_CHAT,
                display_name="Groups",
                connection_config={"token": "t"},
                client_id=bridge_client.id,
                status="active",
                channel_creation_enabled=False,
                preconfigured=False,
            )
            session.add(row)
            await session.flush()
            room = Room(
                transport_room_id=f"!group-{suffix}:test",
                name="group",
                description="",
                bridge_id=row.id,
                external_channel_id=GROUP,
                channel_type="channel_private",
            )
            session.add(room)
            await session.flush()
            await RoomStore().add_client(session, bridge_client.id, room.id)
            await session.commit()
            self.bridge_id = row.id
            self.room_id = room.id

    async def _person_row(self, name: str, *, linked: bool) -> None:
        """Someone the platform told Switch about, and, when linked, the
        member of the workspace who confirmed their chat account."""
        async with self.session_factory() as session:
            client = Client(
                transport_user_id=f"@{name}-{uuid.uuid4().hex[:6]}:test",
                display_name=name,
                type="user",
            )
            session.add(client)
            await session.flush()
            person = ExternalUser(
                bridge_id=self.bridge_id,
                external_user_id=platform_id(name),
                external_username=name,
                client_id=client.id,
            )
            session.add(person)
            await session.flush()
            if linked:
                user = User(
                    name=f"{name}-{uuid.uuid4().hex[:6]}",
                    email=f"{name}-{uuid.uuid4().hex[:6]}@test",
                    role="user",
                    password_hash="x",
                )
                session.add(user)
                await session.flush()
                session.add(
                    TenantMember(
                        tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member"
                    )
                )
                session.add(
                    ExternalUserClaim(
                        external_user_id=person.id,
                        user_id=user.id,
                        verified_at=datetime.now(UTC),
                    )
                )
            await session.commit()

    def teardown(self) -> None:
        self._release()

    def _release(self) -> None:
        try:
            self.run(self._stop())
        finally:
            if self._platform_before is not None:
                GroupChat.platform = self._platform_before
            self.loop.close()
            self._scope.__exit__(None, None, None)

    async def _stop(self) -> None:
        for process in self.processes:
            with contextlib.suppress(Exception):
                await process.stop()
        await self.engine.dispose()

    # ── Reading ──────────────────────────────────────────────────────────────

    async def _until(self, done: Callable[[], bool], what: str) -> None:
        async def wait() -> None:
            while not done():
                await asyncio.sleep(0.01)

        try:
            await asyncio.wait_for(wait(), TIMEOUT)
        except TimeoutError:
            raise AssertionError(f"waited {TIMEOUT}s for {what}") from None

    def _holder(self) -> int:
        holders = [
            number
            for number, process in enumerate(self.processes)
            if process.bridges.holds(self.bridge_id)
        ]
        assert len(holders) == 1, f"{len(holders)} processes hold the bridge"
        return holders[0]

    def _core(self, number: int) -> CollaborationCore:
        core = self.processes[number].bridges.get(self.bridge_id)
        assert core is not None
        return core

    def _chat(self, number: int) -> GroupChat:
        adapter = self._core(number).adapter
        assert isinstance(adapter, GroupChat)
        return adapter

    def _room_service(self, number: int) -> RoomService:
        return self.processes[number].bridges._room_service

    async def _in_room(self) -> set[str]:
        async with self.session_factory() as session:
            return {
                person.external_user_id
                for person in await ExternalUserStore().get_by_room(
                    session, self.room_id
                )
                if person.bridge_id == self.bridge_id
            }

    def _gone(self, person: Person, *, taken_out: bool) -> None:
        person.in_room = False
        if person.standing == "joined" and taken_out:
            person.standing = "taken out"
        elif person.standing != "taken out":
            person.standing = "none"
        self.platform.participants.discard(person.id)

    # ── Steps ────────────────────────────────────────────────────────────────

    def _named(self, data: st.DataObject, names: list[str]) -> str:
        return data.draw(st.sampled_from(sorted(names)), label="person")

    def _standing(self, *standings: str) -> list[str]:
        return [p.name for p in self.people.values() if p.standing in standings]

    @rule(name=st.sampled_from(PEOPLE), process=st.integers(0, 1))
    def someone_is_added(self, name: str, process: int) -> None:
        self.add_to_room(name, process)

    @precondition(lambda self: self._standing("invited", "taken out"))
    @rule(data=st.data(), heard_by=st.integers(0, 1), joined_on=st.integers(0, 1))
    def someone_invited_asks(
        self, data: st.DataObject, heard_by: int, joined_on: int
    ) -> None:
        """Someone invited, or taken out after joining, asks to join."""
        name = self._named(data, self._standing("invited", "taken out"))
        self.ask_to_join(name, heard_by, joined_on)

    @precondition(lambda self: self._standing("none", "invited", "taken out"))
    @rule(data=st.data(), heard_by=st.integers(0, 1), joined_on=st.integers(0, 1))
    def anyone_asks(self, data: st.DataObject, heard_by: int, joined_on: int) -> None:
        """Anyone holding the link, a forwarded one included, asks to join."""
        name = self._named(data, self._standing("none", "invited", "taken out"))
        self.ask_to_join(name, heard_by, joined_on)

    @precondition(lambda self: self._standing("joined"))
    @rule(data=st.data(), heard_by=st.integers(0, 1))
    def someone_leaves(self, data: st.DataObject, heard_by: int) -> None:
        self.leave(self._named(data, self._standing("joined")), heard_by)

    @precondition(lambda self: any(p.in_room for p in self.people.values()))
    @rule(data=st.data(), process=st.integers(0, 1), heard_by=st.integers(0, 1))
    def someone_is_taken_out(
        self, data: st.DataObject, process: int, heard_by: int
    ) -> None:
        name = self._named(data, [p.name for p in self.people.values() if p.in_room])
        self.take_out(name, process, heard_by)

    def _refusal(self, person: Person, in_room: Collection[str]) -> str | None:
        """Why adding the person is refused, given who is in the room; None
        when they are invited."""
        if person.standing == "taken out":
            return "an invitation refused: taken out before"
        if not person.linked:
            return "an invitation refused: not linked"
        if person.name not in in_room and len(in_room) >= LIMIT:
            return "an invitation refused: the group is full"
        return None

    def _admit(self, person: Person, process: int) -> None:
        if person.standing != "joined":
            person.standing = "invited"
            person.expires_in = INVITATION_LIFETIME
        person.in_room = True
        person.seen_by = person.seen_by | {process}

    def _names_in_room(self) -> set[str]:
        return {p.name for p in self.people.values() if p.in_room}

    def add_to_room(self, name: str, process: int) -> None:
        """Someone is added to the room, from either process: invited, and
        sent the way in, unless they cannot be or are in the group already."""
        person = self.people[name]
        refusal = self._refusal(person, self._names_in_room())
        before = len(self.platform.invites)
        missed = self.run(
            self._room_service(process).add_users_to_room(self.room_id, [name])
        )
        if refusal is not None:
            assert missed == [name], f"{name} was invited, expected {refusal}"
            note(refusal)
            return
        assert missed == [], f"{name} could not be invited: {missed}"
        expected = [] if person.standing == "joined" else [person.id]
        assert self.platform.invites[before:] == expected, (
            f"{name} ({person.standing}) was sent {self.platform.invites[before:]}"
        )
        self._admit(person, process)

    @rule(
        names=st.lists(st.sampled_from(PEOPLE), min_size=2, max_size=2, unique=True),
        first=st.integers(0, 1),
        second=st.integers(0, 1),
    )
    def two_are_added_at_once(self, names: list[str], first: int, second: int) -> None:
        self.add_two_at_once(names[0], names[1], first, second)

    def add_two_at_once(self, a: str, b: str, first: int, second: int) -> None:
        """Two people are added at the same moment, through either process.
        What comes of it is what one order or the other would give: never
        both into a group with one place left.

        Which of two racing for the last place wins is up to the database,
        and Hypothesis needs a run to go the same way each time it replays
        it, so the winner is taken out again afterwards: either way the
        room is left as it was."""
        people = (self.people[a], self.people[b])
        in_room = self._names_in_room()
        before = len(self.platform.invites)
        missed = self.run(self._add_together(a, b, first, second))
        refused = {a: missed[0] == [a], b: missed[1] == [b]}
        outcomes: list[dict[str, str | None]] = []
        for order in (people, people[::-1]):
            seats = set(in_room)
            outcome: dict[str, str | None] = {}
            for person in order:
                outcome[person.name] = self._refusal(person, seats)
                if outcome[person.name] is None:
                    seats.add(person.name)
            outcomes.append(outcome)
        matching = [
            outcome
            for outcome in outcomes
            if {name: why is not None for name, why in outcome.items()} == refused
        ]
        assert matching, (
            f"{a} and {b} added at once into a room holding {sorted(in_room)}: "
            f"refused {refused}, which no order of the two gives"
        )
        outcome = matching[0]
        if len(in_room) == LIMIT - 1 and all(
            self._refusal(person, in_room) is None and person.name not in in_room
            for person in people
        ):
            note("two added at once for the last place")
        for name, why in outcome.items():
            if why is not None:
                note(why)
        expected = sorted(
            person.id
            for person in people
            if outcome[person.name] is None and person.standing != "joined"
        )
        assert sorted(self.platform.invites[before:]) == expected, (
            f"{a} and {b} added at once were sent {self.platform.invites[before:]}, "
            f"expected {expected}"
        )
        for person, process in zip(people, (first, second), strict=True):
            if outcome[person.name] is None:
                self._admit(person, process)
        if outcomes[0] != outcomes[1]:
            (winner,) = [p for p in people if outcome[p.name] is None]
            seen_by = winner.seen_by
            self.take_out(winner.name, first, second)
            winner.seen_by = seen_by

    async def _add_together(
        self, a: str, b: str, first: int, second: int
    ) -> tuple[list[str], list[str]]:
        missed_a, missed_b = await asyncio.gather(
            self._room_service(first).add_users_to_room(self.room_id, [a]),
            self._room_service(second).add_users_to_room(self.room_id, [b]),
        )
        return missed_a, missed_b

    # ── A room whose group is still being made ───────────────────────────────

    async def pending_room(self, request: str) -> str:
        """A second room on the bridge, on the placeholder of a group the
        platform is still making."""
        async with self.session_factory() as session:
            room = Room(
                transport_room_id=f"!pending-{uuid.uuid4().hex[:8]}:test",
                name=f"pending {request}",
                description="",
                bridge_id=self.bridge_id,
                external_channel_id=f"{PENDING}{request}",
                channel_type="channel_private",
            )
            session.add(room)
            await session.flush()
            bridge = await session.get(CollaborationBridge, self.bridge_id)
            assert bridge is not None
            await RoomStore().add_client(session, bridge.client_id, room.id)
            await session.commit()
            return room.id

    async def group_made(self, process: int, request: str, group: str) -> None:
        """The platform names the group made for a placeholder, to either
        process (`PlatformAdapter._on_channel_migrated`)."""
        moved = await self._core(process)._handle_channel_migrated(
            f"{PENDING}{request}", group
        )
        assert moved, f"no room moved off {PENDING}{request}"

    def ask_to_join(self, name: str, heard_by: int, joined_on: int) -> None:
        """Someone holding the link asks to join, and the request reaches
        either process. Once approved, the platform reports them joined,
        again to either."""
        person = self.people[name]
        assert person.standing != "joined"
        self.requests += 1
        ref = f"jr-{self.requests}"
        expected = person.may_join()
        self.run(
            self._chat(heard_by).hear_join_request(
                InboundJoinRequest(
                    channel_id=GROUP,
                    external_user_id=person.id,
                    external_username=name,
                    request_ref=ref,
                )
            )
        )
        answers = [
            approved for answered, approved in self.platform.answers if answered == ref
        ]
        assert answers == [expected], (
            f"{name} ({person.standing}"
            f"{', lapsed' if person.lapsed else ''}"
            f"{'' if person.linked else ', not linked'}) asked to join and was "
            f"answered {answers}, expected {[expected]}"
        )
        if heard_by != self._holder():
            note("a request heard by the quiet copy")
        if not expected:
            if not person.linked:
                note("a stranger turned away")
            elif person.standing == "taken out":
                note("a person taken out after joining turned away")
            elif person.lapsed:
                note("a lapsed invitation turned away")
            else:
                note("a member never invited turned away")
            return
        note("an invited person let in")
        self.platform.participants.add(person.id)
        self.run(self._chat(joined_on).hear_join(person.id, name))
        person.standing = "joined"
        person.in_room = True
        person.seen_by = person.seen_by | {joined_on}

    def leave(self, name: str, heard_by: int) -> None:
        """Someone in the group leaves it on their own; either process hears."""
        person = self.people[name]
        assert person.standing == "joined"
        if heard_by not in person.seen_by:
            note("a leave heard by the process that did not add them")
        self.run(self._chat(heard_by).hear_leave(person.id, None))
        self._gone(person, taken_out=False)

    def take_out(self, name: str, process: int, heard_by: int) -> None:
        """Someone is taken out of the room in Switch, from either process.
        Someone in the group is removed from it there, which the platform
        reports later, to either process."""
        person = self.people[name]
        assert person.in_room
        was_participant = person.id in self.platform.participants
        refused = self.run(
            self._room_service(process).remove_people_from_room(
                self.room_id,
                [person.id],
                removed_by="an operator",
                removed_by_kind="user",
                from_channel=True,
            )
        )
        assert refused == []
        if was_participant:
            assert self.platform.removals[-1] == person.id
            self.run(self._chat(heard_by).hear_leave(person.id, "Switch"))
        self._gone(person, taken_out=True)

    @rule()
    def time_passes(self) -> None:
        self.run(self._age_invitations())
        for person in self.people.values():
            if person.standing == "invited":
                person.expires_in -= TICK

    async def _age_invitations(self) -> None:
        async with self.session_factory() as session:
            await session.execute(
                text(
                    "UPDATE channel_invitations SET expires_at = expires_at - "
                    f"interval '{TICK.days} days'"
                )
            )
            await session.commit()

    @rule()
    def line_up(self) -> None:
        """The holder lines the room up with the group, as it does hourly."""
        self.run(self._core(self._holder()).sync_channel_members(GROUP))
        for person in self.people.values():
            if not person.in_room:
                continue
            if person.lapsed:
                note("a lapsed invitee taken out by the line-up")
                self._gone(person, taken_out=False)
            elif person.standing == "invited":
                note("an invitee still waiting kept by the line-up")

    # ── What must hold ───────────────────────────────────────────────────────

    @invariant()
    def the_room_holds_the_invited_and_joined(self) -> None:
        expected = {p.id for p in self.people.values() if p.in_room}
        actual = self.run(self._in_room())
        assert actual == expected, (
            f"the room holds {sorted(actual)}, expected {sorted(expected)}: "
            + ", ".join(
                f"{p.name} {p.standing}{' lapsed' if p.lapsed else ''}"
                for p in self.people.values()
            )
        )

    @invariant()
    def the_group_never_overflows(self) -> None:
        assert sum(1 for p in self.people.values() if p.in_room) <= LIMIT


def machine_on(url: str) -> type[InvitationMachine]:
    return type("InvitationMachineOnPostgres", (InvitationMachine,), {"url": url})
