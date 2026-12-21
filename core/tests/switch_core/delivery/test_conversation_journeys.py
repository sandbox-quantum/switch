"""Every follow-the-conversation journey, end to end through the router.

The rule tests (`test_conversation.py`) call the decision directly. These
write each message the way production does, through a client's transport, so
the router (`delivery/router.py`) decides it as it is written. The assertion
is what each agent was given: an own event for the message in
`agent_events`, read back from the database.

So if the rules are ever unhooked from the router, these fail. One test per
journey, mirroring the end-to-end demo.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import ColumnElement, delete, func, select, update

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.commands import (
    _cmd_assign_agent,
    _cmd_auto_route,
    _cmd_follow_ups,
    _cmd_routing,
    _cmd_unassign_agent,
)
from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    AdminMessageType,
    admin_extra_content,
)
from switch_core.clients.room_meta import RoomMeta
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentEventRow,
    Client,
    ClientRoom,
    Message,
    PendingAttachmentGroup,
    Room,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.decision.client import DynamicDecisionClient
from switch_core.decision.gate import DecisionGate
from switch_core.decision.routing import RoutingMode
from switch_core.decision.settings import DecisionAvailability, ServerDefault
from switch_core.delivery import router as router_module
from switch_core.delivery.addressing import (
    ADDRESSING_OWNER_ONLY_MESSAGE,
    AddressingResolver,
    ask_owner_to_let_in,
)
from switch_core.delivery.conversation import ConversationSettings
from switch_core.delivery.recipient import AgentRecipient
from switch_core.transport import RoomRef
from tests.routing import Process, process_on
from tests.switch_core.delivery.world import World


class Journey:
    """The world's room, written to through a process's router.

    `say` writes a message as a person or an agent and returns its event id;
    `reached` says which agents were given it. `at` is seconds into the
    journey: before each write, the rows already written are moved back in
    time so the gaps between them are the ones the test gives.
    """

    def __init__(
        self,
        world: World,
        settings: ConversationSettings,
        decisions: DynamicDecisionClient | None = None,
        decision_gate: DecisionGate | None = None,
    ) -> None:
        self.world = world
        self.settings = settings
        self.decisions = decisions
        self.decision_gate = decision_gate
        self.process: Process
        self.room: Room
        self.clients: dict[str, Client] = {}
        self.at: dict[str, float] = {}
        self.notices: list[str] = []
        # What Switch told the room on its own: "auto-route is unavailable".
        self.room_notices: list[str] = []

    async def start(self) -> Journey:
        world = self.world
        self.process = process_on(
            world.session_factory,
            conversation=self.settings,
            decisions=self.decisions,
            decision_gate=self.decision_gate,
        )
        async with world.session_factory() as session:
            room = await RoomStore().get(session, world.room_id)
            assert room is not None
            # alice is claimed by the room's owner, so her room commands are
            # the owner's; bob is someone else in the room.
            room.owner_id = world.owner_id
            self.room = room
            for name in (*world.agents, "alice", "bob", "admin"):
                client = await ClientStore().get_by_transport_user_id(
                    session, world.mxid(name)
                )
                assert client is not None
                self.clients[name] = client
                session.add(ClientRoom(client_id=client.id, room_id=room.id))
            await session.commit()
        self.process.router.use_notices(self._room_notice)
        return self

    async def _room_notice(self, _tenant_id: str, _room: str, body: str) -> None:
        self.room_notices.append(body)
        await self.process.say(
            self.room,
            body,
            sender=self.clients["admin"],
            extra_content=admin_extra_content(AdminMessageType.AUTO_ROUTE_UNAVAILABLE),
        )

    async def _set_the_clock(self, at: float) -> None:
        async with self.world.session_factory() as session:
            for event_id, then in self.at.items():
                await session.execute(
                    update(Message)
                    .where(Message.transport_event_id == event_id)
                    .values(sent_at=_seconds_ago(at - then))
                )
            await session.commit()

    async def say(
        self,
        who: str,
        body: str,
        *,
        at: float,
        thread: str | None = None,
        **content: object,
    ) -> str:
        """Write a message as `who`, `at` seconds in, and return its event id."""
        await self._set_the_clock(at)
        event_id = await self.process.say(
            self.room,
            body,
            sender=self.clients[who],
            thread_root_id=thread,
            extra_content=content or None,
        )
        self.at[event_id] = at
        await self.process.idle()
        return event_id

    post = say

    async def send_file(
        self,
        who: str,
        filename: str,
        *,
        at: float,
        thread: str | None = None,
        caption: str | None = None,
        group: dict[str, object] | None = None,
    ) -> str:
        """Write one file as `who`, `at` seconds in, and return its event id."""
        await self._set_the_clock(at)
        event_id = await self.process.send_file(
            self.room,
            filename,
            sender=self.clients[who],
            caption=caption,
            group=group,
            thread_root_id=thread,
        )
        self.at[event_id] = at
        await self.process.idle()
        return event_id

    async def payloads(self, message_key: str) -> dict[str, MessagePayload]:
        """Each agent's own event for `message_key`, by agent name."""
        ids = {agent.id: name for name, agent in self.world.agents.items()}
        async with self.world.session_factory() as session:
            rows = (
                await session.scalars(
                    select(AgentEventRow).where(
                        AgentEventRow.message_key == message_key
                    )
                )
            ).all()
        payloads = {}
        for row in rows:
            payload = AgentEvent.model_validate(row.payload).payload
            assert isinstance(payload, MessagePayload)
            payloads[ids[row.agent_id]] = payload
        return payloads

    async def after_the_wait(self) -> None:
        """Every multi-file post still waiting for files is given up on and
        decided with the files that arrived."""
        async with tenant_session(
            self.world.session_factory, TENANT_ZERO_ID
        ) as session:
            await session.execute(
                update(PendingAttachmentGroup).values(
                    deadline=PendingAttachmentGroup.deadline - timedelta(minutes=10)
                )
            )
            await session.commit()
        await self.process.router.flush_due_groups(TENANT_ZERO_ID)
        await self.process.idle()

    async def reached(self, event_id: str) -> set[str]:
        """The agents given `event_id` as one of their own events."""
        ids = {agent.id: name for name, agent in self.world.agents.items()}
        async with self.world.session_factory() as session:
            agent_ids = (
                await session.scalars(
                    select(AgentEventRow.agent_id).where(
                        AgentEventRow.message_key == event_id
                    )
                )
            ).all()
        return {ids[agent_id] for agent_id in agent_ids}

    async def auto_replies(self, who: str) -> list[str]:
        """What Switch has posted on `who`'s behalf: refusals and notices."""
        async with self.world.session_factory() as session:
            rows = (
                await session.scalars(
                    select(Message).where(
                        Message.room_id == self.room.id,
                        Message.sender_id == self.world.mxid(who),
                    )
                )
            ).all()
        return [row.body or "" for row in rows if AUTO_REPLY_FLAG in row.content]

    # ── Room commands, run by the Switch app ────────────────────────────────

    def _host(self, at: float) -> SimpleNamespace:
        world = self.world

        async def _resolve_room_meta(_transport_room_id: str) -> RoomMeta:
            return RoomMeta(room_id=world.room_id, name="room")

        async def _reply_command(_room: str, body: str, **_kw: object) -> None:
            self.notices.append(body)
            await self.say(
                "admin", body, at=at, **{ADMIN_MARKER: {"type": "command_result"}}
            )

        return SimpleNamespace(
            session_factory=world.session_factory,
            _resolve_room_meta=_resolve_room_meta,
            reply_command=_reply_command,
            _room_store=RoomStore(),
            _agent_store=AgentStore(),
            _room_role_store=RoomRoleStore(),
            _external_user_store=ExternalUserStore(),
            client_store=ClientStore(),
            _connections=SimpleNamespace(live_connection_ids=lambda: set()),
            _addressing=AddressingResolver(
                room_store=RoomStore(),
                room_role_store=RoomRoleStore(),
                client_store=ClientStore(),
                agent_store=AgentStore(),
                external_user_store=ExternalUserStore(),
                live_connection_ids=lambda: set(),
            ),
            _decision_availability=(
                self.decisions.availability
                if self.decisions is not None
                else DecisionAvailability(
                    server=ServerDefault(
                        endpoint_url=None, api_key=None, endpoint_allowed=True
                    ),
                    store=DecisionSettingsStore(),
                    default_routing=RoutingMode.FOLLOW_UPS,
                )
            ),
        )

    async def command(self, who: str, command: str, args: str, *, at: float) -> str:
        """Run a room command as `who`; return Switch's reply."""
        handlers = {
            "assign-agent": _cmd_assign_agent,
            "unassign-agent": _cmd_unassign_agent,
            "follow-ups": _cmd_follow_ups,
            "auto-route": _cmd_auto_route,
        }
        event = SimpleNamespace(
            command=command, args=args, thread_id=None, user_id=self.world.mxid(who)
        )
        await handlers[command](
            self._host(at),  # type: ignore[arg-type]
            RoomRef(room_id=self.room.transport_room_id),
            event,  # type: ignore[arg-type]
            False,
        )
        return self.notices[-1]


def _seconds_ago(seconds: float) -> ColumnElement[datetime]:
    return func.now() - timedelta(seconds=seconds)


ON = ConversationSettings(window_seconds=300, default_routing=RoutingMode.FOLLOW_UPS)


@pytest.fixture
async def room(world: World) -> Journey:
    return await Journey(world, ON).start()


async def _owner_only(world: World, agent: str) -> None:
    """Make `agent` answer only its owner, who has claimed alice, not bob."""
    async with world.session_factory() as session:
        row = await AgentStore().get(session, world.agents[agent].id)
        assert row is not None
        row.addressing_policy = owner_only_policy([]).model_dump(mode="json")
        await session.commit()


class TestJourneys:
    async def test_1_a_mention_works_as_today(self, room: Journey) -> None:
        told = await room.say("alice", "@helper what does just up do?", at=0)

        assert await room.reached(told) == {"helper"}

    async def test_2_a_reply_in_the_agents_thread_reaches_it(
        self, room: Journey
    ) -> None:
        await room.say("alice", "@helper what does just up do?", at=0)
        answer = await room.post("helper", "It starts the stack", at=5)

        told = await room.say("alice", "why two database roles?", at=30, thread=answer)

        assert await room.reached(told) == {"helper"}

    async def test_3_in_a_thread_a_mention_still_wins(self, room: Journey) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)

        told = await room.say(
            "alice", "@reviewer what do you think?", at=30, thread=answer
        )

        assert await room.reached(told) == {"reviewer"}

    async def test_4_the_agent_that_spoke_last_owns_the_thread(
        self, room: Journey
    ) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)
        await room.say("alice", "@reviewer what do you think?", at=10, thread=answer)
        await room.post("reviewer", "One nit", at=20, thread=answer)

        told = await room.say("alice", "which nit?", at=30, thread=answer)

        assert await room.reached(told) == {"reviewer"}

    async def test_5_thanks_wakes_nobody(self, room: Journey) -> None:
        answer = await room.post("helper", "Done", at=0)

        told = await room.say("alice", "thanks!", at=30, thread=answer)

        assert await room.reached(told) == set()

    async def test_6_the_next_channel_message_reaches_the_agent(
        self, room: Journey
    ) -> None:
        await room.say("alice", "@helper what does just migrate do?", at=0)
        await room.post("helper", "It applies migrations", at=10)
        first = await room.say("alice", "and what does just down do?", at=40)
        await room.post("helper", "It stops the stack", at=50)
        second = await room.say("alice", "and just reset?", at=80)

        assert await room.reached(first) == {"helper"}
        assert await room.reached(second) == {"helper"}

    async def test_7_it_stops_when_someone_else_speaks(self, room: Journey) -> None:
        await room.say("alice", "@helper where is addressing decided?", at=0)
        await room.post("helper", "In delivery/addressing.py", at=10)
        bob = await room.say("bob", "lunch at 1 anyone?", at=20)
        told = await room.say("alice", "and which file has the tests?", at=30)

        assert await room.reached(bob) == set()
        assert await room.reached(told) == set()

    async def test_8_it_stops_after_the_window(self, room: Journey) -> None:
        await room.say("alice", "@helper what port does the gateway use?", at=0)
        await room.post("helper", "5173", at=10)

        told = await room.say("alice", "and the Mattermost port?", at=10 + 301)

        assert await room.reached(told) == set()

    async def test_9_a_question_to_the_room_reaches_nobody(self, room: Journey) -> None:
        told = await room.say("bob", "anyone know why the deploy failed?", at=0)

        assert await room.reached(told) == set()

    async def test_10_a_follow_up_from_someone_not_allowed_is_dropped_quietly(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        answer = await room.post("helper", "It starts the stack", at=0)

        from_bob = await room.say("bob", "hello? are you there?", at=30, thread=answer)
        from_alice = await room.say("alice", "why?", at=40, thread=answer)

        assert await room.reached(from_bob) == set()
        assert await room.reached(from_alice) == {"helper"}
        refusals = await room.auto_replies("helper")
        assert not any(
            "can't talk to me" in body or "only talk" in body for body in refusals
        )

    async def test_11_after_assign_agent_every_message_reaches_it(
        self, room: Journey
    ) -> None:
        reply = await room.command("alice", "assign-agent", "@helper", at=0)
        question = await room.say("bob", "anyone know why the deploy failed?", at=10)
        chat = await room.say("alice", "morning all", at=20)

        assert reply.startswith("Routing here is now **One agent (helper)**")
        assert await room.reached(question) == {"helper"}
        assert await room.reached(chat) == {"helper"}

    async def test_12_with_an_assigned_agent_a_mention_still_wins(
        self, room: Journey
    ) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.say("alice", "@reviewer can you look at my PR?", at=10)

        assert await room.reached(told) == {"reviewer"}

    async def test_13_follow_ups_off_then_on(self, room: Journey) -> None:
        answer = await room.post("helper", "It runs the tests", at=0)

        off = await room.command("alice", "follow-ups", "off", at=10)
        while_off = await room.say(
            "alice", "how long does it take?", at=20, thread=answer
        )
        on = await room.command("alice", "follow-ups", "on", at=30)
        while_on = await room.say(
            "alice", "which tests are slow?", at=40, thread=answer
        )

        assert off.startswith("Routing here is now **Mentions only**")
        assert await room.reached(while_off) == set()
        assert on.startswith("Routing here is now **Follow-ups**")
        assert await room.reached(while_on) == {"helper"}

    async def test_14_unassign_and_a_refused_assign(
        self, world: World, room: Journey
    ) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)
        unassigned = await room.command("alice", "unassign-agent", "", at=10)
        question = await room.say("bob", "has anyone seen the build logs?", at=20)
        await _owner_only(world, "reviewer")
        refused = await room.command("bob", "assign-agent", "@reviewer", at=30)
        after = await room.say("bob", "can someone check the release notes?", at=40)

        assert unassigned.startswith(
            "Routing here is now **Follow-ups** (the server default)"
        )
        assert await room.reached(question) == set()
        # Assigning is a room setting, and bob is not the room's owner.
        assert refused.startswith("Only the room's owner or a room admin")
        assert await room.reached(after) == set()


class TestRoutingModes:
    """`!routing` sets one mode, and each mode decides what an untagged
    message does, end to end."""

    async def command_routing(self, room: Journey, args: str, *, at: float) -> str:
        event = SimpleNamespace(
            command="routing",
            args=args,
            thread_id=None,
            user_id=room.world.mxid("alice"),
        )
        await _cmd_routing(
            room._host(at),  # type: ignore[arg-type]
            RoomRef(room_id=room.room.transport_room_id),
            event,  # type: ignore[arg-type]
            False,
        )
        return room.notices[-1]

    async def test_mentions_only_delivers_nothing_untagged(self, room: Journey) -> None:
        reply = await self.command_routing(room, "mentions", at=0)
        await room.say("alice", "@helper what does just up do?", at=5)
        await room.post("helper", "It starts the stack", at=10)
        untagged = await room.say("alice", "and just down?", at=20)
        tagged = await room.say("alice", "@helper and just down?", at=30)

        assert reply.startswith("Routing here is now **Mentions only**")
        assert await room.reached(untagged) == set()
        assert await room.reached(tagged) == {"helper"}

    async def test_one_agent_gets_every_untagged_message(self, room: Journey) -> None:
        reply = await self.command_routing(room, "one-agent @helper", at=0)
        answer = await room.post("reviewer", "One nit", at=5)
        in_thread = await room.say("alice", "which nit?", at=10, thread=answer)
        question = await room.say("bob", "anyone around?", at=20)

        assert reply.startswith("Routing here is now **One agent (helper)**")
        assert await room.reached(in_thread) == {"helper"}
        assert await room.reached(question) == {"helper"}

    async def test_follow_ups_reach_the_thread_s_agent(self, room: Journey) -> None:
        await self.command_routing(room, "follow-ups", at=0)
        answer = await room.post("reviewer", "One nit", at=5)

        told = await room.say("alice", "which nit?", at=10, thread=answer)

        assert await room.reached(told) == {"reviewer"}

    async def test_a_one_to_one_room_on_follow_ups(
        self, world: World, room: Journey
    ) -> None:
        # Journey puts alice and bob in the room; a one-to-one room has alice.
        await world.remove_agent("reviewer")
        await world.leave("bob")

        told = await room.say("alice", "can you look at the logs?", at=0)

        assert await room.reached(told) == {"helper"}
        assert (await room.payloads(told))["helper"].follow_up == "one_to_one"

    async def test_a_one_to_one_room_on_mentions_only(
        self, world: World, room: Journey
    ) -> None:
        await world.remove_agent("reviewer")
        await world.leave("bob")
        await self.command_routing(room, "mentions", at=0)

        told = await room.say("alice", "can you look at the logs?", at=10)

        assert await room.reached(told) == set()

    async def test_default_follows_the_workspace_default(
        self, world: World, room: Journey
    ) -> None:
        await self.command_routing(room, "follow-ups", at=0)
        async with tenant_session(world.session_factory, TENANT_ZERO_ID) as session:
            await DecisionSettingsStore().set_default_routing(
                session, TENANT_ZERO_ID, RoutingMode.MENTIONS_ONLY
            )
            await session.commit()
        answer = await room.post("helper", "It starts the stack", at=5)
        own = await room.say("alice", "why?", at=10, thread=answer)
        reply = await self.command_routing(room, "default", at=20)
        defaulted = await room.say("alice", "why two?", at=30, thread=answer)

        assert await room.reached(own) == {"helper"}
        assert reply.startswith(
            "Routing here is now **Mentions only** (the workspace default)"
        )
        assert await room.reached(defaulted) == set()

    async def test_show_and_usage(self, room: Journey) -> None:
        shown = await self.command_routing(room, "", at=0)
        usage = await self.command_routing(room, "sometimes", at=5)
        no_agent = await self.command_routing(room, "one-agent", at=10)
        unknown = await self.command_routing(room, "one-agent @nobody", at=15)

        assert shown.startswith("Routing here is **Follow-ups** (the server default)")
        assert usage.startswith("Usage: `!routing`")
        assert no_agent.startswith("Name the agent")
        assert unknown.startswith("No agent named `nobody`")

    async def test_auto_route_is_refused_where_it_cannot_act(
        self, room: Journey
    ) -> None:
        refused = await self.command_routing(room, "auto", at=0)

        assert refused.endswith("Nothing was changed.")
        assert "Auto-route needs a decision service." in refused


async def _refusals(room: Journey, who: str) -> list[tuple[str, str | None]]:
    """What Switch posted on `who`'s behalf, in order, each with the message
    it threads off."""
    async with room.world.session_factory() as session:
        rows = (
            await session.scalars(
                select(Message)
                .where(
                    Message.room_id == room.room.id,
                    Message.sender_id == room.world.mxid(who),
                )
                .order_by(Message.seq)
            )
        ).all()
    return [
        (row.body or "", row.thread_root_event_id)
        for row in rows
        if AUTO_REPLY_FLAG in row.content
    ]


class TestOneAgentRefusesAsAMentionDoes:
    """In a One agent room every untagged message is for the one agent, so a
    sender its policy refuses hears what a mention would have got. The other
    modes stay quiet."""

    async def test_an_untagged_message_gets_the_refusal_a_mention_gets(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await room.command("alice", "assign-agent", "@helper", at=0)

        mentioned = await room.say("bob", "@helper can you look at the deploy?", at=10)
        untagged = await room.say("bob", "can you look at the deploy?", at=20)

        assert await room.reached(mentioned) == set()
        assert await room.reached(untagged) == set()
        [(to_mention, under_mention), (to_untagged, under_untagged)] = await _refusals(
            room, "helper"
        )
        assert to_untagged == to_mention
        assert to_untagged == ask_owner_to_let_in(
            ADDRESSING_OWNER_ONLY_MESSAGE, "o", "bob"
        )
        assert (under_mention, under_untagged) == (mentioned, untagged)

    async def test_each_message_is_refused_once_and_the_refusal_reaches_nobody(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await room.command("alice", "assign-agent", "@helper", at=0)

        first = await room.say("bob", "anyone around?", at=10)
        second = await room.say("bob", "hello?", at=20)

        refusals = await _refusals(room, "helper")
        # As for mentions: one refusal for every message, none for a refusal.
        assert [under for _, under in refusals] == [first, second]
        async with world.session_factory() as session:
            posted = (
                await session.scalars(
                    select(Message.transport_event_id).where(
                        Message.room_id == room.room.id,
                        Message.sender_id == world.mxid("helper"),
                    )
                )
            ).all()
        for refusal in posted:
            assert await room.reached(refusal) == set()

    async def test_a_sender_it_answers_is_delivered_without_a_refusal(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.say("alice", "can you look at the deploy?", at=10)

        assert await room.reached(told) == {"helper"}
        assert not any(
            "talk to me" in body or "only talk" in body
            for body, _ in await _refusals(room, "helper")
        )

    async def test_another_agent_in_the_room_says_nothing(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await _owner_only(world, "reviewer")
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.say("bob", "can you look at the deploy?", at=10)

        assert [under for _, under in await _refusals(room, "helper")] == [told]
        assert await _refusals(room, "reviewer") == []

    async def test_a_follow_up_it_may_not_answer_stays_quiet(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await world.set_routing(RoutingMode.FOLLOW_UPS)
        answer = await room.post("helper", "It starts the stack", at=0)

        told = await room.say("bob", "why?", at=10, thread=answer)

        assert await room.reached(told) == set()
        assert await _refusals(room, "helper") == []

    async def test_a_one_to_one_message_it_may_not_answer_stays_quiet(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await world.remove_agent("reviewer")
        await world.leave("alice")

        told = await room.say("bob", "can you look at the logs?", at=0)

        assert await room.reached(told) == set()
        assert await _refusals(room, "helper") == []

    async def test_a_file_gets_the_refusal_a_mention_gets(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        await room.command("alice", "assign-agent", "@helper", at=0)

        mentioned = await room.say("bob", "@helper can you read this?", at=10)
        told = await room.send_file("bob", "deploy.log", at=20)

        assert await room.reached(told) == set()
        [(to_mention, _), (to_file, under_file)] = await _refusals(room, "helper")
        assert to_file == to_mention
        assert under_file == told
        assert mentioned != told


class TestWhyTheAgentWasGivenIt:
    """The event names the rule that delivered a follow-up, so the agent's
    session can tell a message it may leave alone from one that asked it."""

    async def test_a_mention_names_no_rule(self, room: Journey) -> None:
        told = await room.say("alice", "@helper what does just up do?", at=0)

        payload = (await room.payloads(told))["helper"]
        assert payload.follow_up is None
        assert payload.routed is False

    async def test_a_reply_in_the_agents_thread(self, room: Journey) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)

        told = await room.say("alice", "why two database roles?", at=30, thread=answer)

        assert (await room.payloads(told))["helper"].follow_up == "thread_follow_up"

    async def test_the_next_channel_message(self, room: Journey) -> None:
        await room.say("alice", "@helper what does just migrate do?", at=0)
        await room.post("helper", "It applies migrations", at=10)

        told = await room.say("alice", "and what does just down do?", at=40)

        assert (await room.payloads(told))["helper"].follow_up == "channel_follow_up"

    async def test_the_assigned_agent(self, room: Journey) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.say("bob", "anyone know why the deploy failed?", at=10)

        assert (await room.payloads(told))["helper"].follow_up == "main_agent"

    async def test_a_mention_of_the_assigned_agent_names_no_rule(
        self, room: Journey
    ) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.say("alice", "@helper are you there?", at=10)

        assert (await room.payloads(told))["helper"].follow_up is None


class TestAttachments:
    """A post with files follows the conversation as a text message does
    (CHOO-4067): the rules read the first file's text and thread, and the
    agent is given the post with every file on it."""

    async def test_the_assigned_agent_gets_a_file(self, room: Journey) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.send_file("bob", "deploy.log", at=10)

        assert await room.reached(told) == {"helper"}

    async def test_followed_text_and_file_carry_the_mid_turn_setting(
        self, room: Journey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(AgentRecipient, "_mid_turn_delivery", lambda _self: "queue")
        await room.say("alice", "@helper can you read this?", at=0)
        await room.post("helper", "Yes, send it", at=10)
        text_id = await room.say("alice", "here is the context", at=20)
        file_id = await room.send_file("alice", "screen.png", at=30, caption="here")

        for event_id in (text_id, file_id):
            payload = (await room.payloads(event_id))["helper"]
            assert payload.mid_turn_delivery == "queue"

    async def test_a_file_follows_the_agents_answer(self, room: Journey) -> None:
        await room.say("alice", "@helper can you read a screenshot?", at=0)
        await room.post("helper", "Yes, send it", at=10)

        told = await room.send_file("alice", "screen.png", at=20, caption="here")

        assert await room.reached(told) == {"helper"}

    async def test_a_file_in_the_agents_thread_reaches_it(self, room: Journey) -> None:
        answer = await room.post("helper", "Which log?", at=0)

        told = await room.send_file("alice", "app.log", at=10, thread=answer)

        assert await room.reached(told) == {"helper"}
        payload = (await room.payloads(told))["helper"]
        assert payload.thread_id == answer
        assert payload.follow_up == "thread_follow_up"

    async def test_a_file_that_mentions_someone_else_follows_nothing(
        self, room: Journey
    ) -> None:
        answer = await room.post("helper", "Which log?", at=0)

        told = await room.send_file(
            "alice", "app.log", at=10, thread=answer, caption="@bob have a look"
        )

        assert await room.reached(told) == set()

    async def test_a_mention_on_a_file_still_wins(self, room: Journey) -> None:
        await room.command("alice", "assign-agent", "@helper", at=0)

        told = await room.send_file(
            "alice", "pr.diff", at=10, caption="@reviewer can you check this?"
        )

        assert await room.reached(told) == {"reviewer"}

    async def test_a_file_from_someone_not_allowed_is_dropped_quietly(
        self, world: World, room: Journey
    ) -> None:
        await _owner_only(world, "helper")
        answer = await room.post("helper", "Which log?", at=0)

        told = await room.send_file("bob", "app.log", at=10, thread=answer)

        assert await room.reached(told) == set()
        refusals = await room.auto_replies("helper")
        assert not any(
            "can't talk to me" in body or "only talk" in body for body in refusals
        )

    async def test_a_file_to_the_room_reaches_nobody(self, room: Journey) -> None:
        told = await room.send_file("bob", "lunch-menu.pdf", at=0)

        assert await room.reached(told) == set()

    async def test_follow_ups_off_stops_a_file(self, room: Journey) -> None:
        answer = await room.post("helper", "Which log?", at=0)
        await room.command("alice", "follow-ups", "off", at=5)

        told = await room.send_file("alice", "app.log", at=10, thread=answer)

        assert await room.reached(told) == set()

    async def test_a_multi_file_post_is_delivered_once_with_every_file(
        self, room: Journey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(router_module, "ATTACHMENT_GROUP_TIMEOUT_SECONDS", 60.0)
        answer = await room.post("helper", "Send me the screenshots", at=0)
        for index, name in enumerate(("one.png", "two.png", "three.png")):
            await room.send_file(
                "alice",
                name,
                at=10,
                thread=answer,
                caption="the three screens" if index == 0 else None,
                group={"id": "grp-1", "index": index, "total": 3},
            )

        assert await room.reached("grp-1") == {"helper"}
        payload = (await room.payloads("grp-1"))["helper"]
        assert [a.filename for a in payload.attachments] == [
            "one.png",
            "two.png",
            "three.png",
        ]
        assert payload.thread_id == answer

    async def test_a_multi_file_post_given_up_on_still_follows(
        self, room: Journey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(router_module, "ATTACHMENT_GROUP_TIMEOUT_SECONDS", 60.0)
        await room.command("alice", "assign-agent", "@helper", at=0)
        await room.send_file(
            "bob", "one.png", at=10, group={"id": "grp-2", "index": 0, "total": 2}
        )

        assert await room.reached("grp-2") == set()
        await room.after_the_wait()

        assert await room.reached("grp-2") == {"helper"}
        payload = (await room.payloads("grp-2"))["helper"]
        assert [a.filename for a in payload.attachments] == ["one.png"]

    async def test_a_file_in_a_direct_room_reaches_its_agent_once(
        self, world: World, room: Journey
    ) -> None:
        async with world.session_factory() as session:
            await session.execute(
                update(Room)
                .where(Room.id == world.room_id)
                .values(channel_type="direct")
            )
            # A direct room is one agent's: helper is left alone in it.
            await RoomStore().remove_agents(
                session, world.room_id, [world.agents["reviewer"].id]
            )
            await session.execute(
                delete(ClientRoom).where(
                    ClientRoom.client_id == room.clients["reviewer"].id,
                    ClientRoom.room_id == world.room_id,
                )
            )
            await session.commit()

        told = await room.send_file("alice", "notes.md", at=0)

        assert await room.reached(told) == {"helper"}
        async with world.session_factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(AgentEventRow)
                .where(AgentEventRow.message_key == told)
            )
        assert count == 1

    async def test_a_post_given_up_on_reads_only_what_came_before_it(
        self, room: Journey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Another agent speaks in the thread while the post waits for files
        # that never come: written after the post began, it does not count.
        monkeypatch.setattr(router_module, "ATTACHMENT_GROUP_TIMEOUT_SECONDS", 60.0)
        answer = await room.post("helper", "Send me the screenshots", at=0)
        await room.send_file(
            "alice",
            "one.png",
            at=10,
            thread=answer,
            group={"id": "grp-3", "index": 0, "total": 3},
        )
        # Written after the first file. At the same moment: a member who
        # joined after a post began is not given it, and this world's members
        # joined moments ago, so the file is not moved back past them.
        await room.post("reviewer", "I can look too", at=10, thread=answer)

        await room.after_the_wait()

        assert await room.reached("grp-3") == {"helper"}

    async def test_a_post_is_delivered_in_the_thread_it_was_routed_by(
        self, room: Journey
    ) -> None:
        # Only the first file carries the thread, and the post completes on
        # a later one.
        answer = await room.post("helper", "Send me the screenshots", at=0)
        for index, name in enumerate(("one.png", "two.png")):
            await room.send_file(
                "alice",
                name,
                at=10,
                thread=answer if index == 0 else None,
                group={"id": "grp-4", "index": index, "total": 2},
            )

        assert await room.reached("grp-4") == {"helper"}
        payload = (await room.payloads("grp-4"))["helper"]
        assert payload.thread_id == answer

    async def test_a_slow_post_is_timed_from_its_first_file(
        self, room: Journey
    ) -> None:
        # The first file is inside the window after the agent's answer; the
        # last lands outside it. The post is as old as its first file.
        await room.say("alice", "@helper can you read screenshots?", at=0)
        await room.post("helper", "Yes, send them", at=5)
        await room.send_file(
            "alice", "one.png", at=300, group={"id": "grp-5", "index": 0, "total": 2}
        )
        await room.send_file(
            "alice", "two.png", at=330, group={"id": "grp-5", "index": 1, "total": 2}
        )

        assert await room.reached("grp-5") == {"helper"}

    async def test_a_filename_is_not_read_as_text(self, room: Journey) -> None:
        # With no caption the file's body is its filename, which looks like
        # a mention here. It is no text of the sender's.
        answer = await room.post("helper", "Which report?", at=0)

        told = await room.send_file("alice", "@2024-q3.csv", at=10, thread=answer)

        assert await room.reached(told) == {"helper"}

    async def test_a_post_not_known_to_name_nobody_does_not_follow(
        self, room: Journey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Whether the post names reviewer cannot be worked out. It may have
        # (by alias or role), so it is not handed to the thread's owner.
        answer = await room.post("helper", "Which log?", at=0)
        addressed_by = AgentRecipient.addressed_by

        async def failing(self: AgentRecipient, session: Any, event: Any) -> bool:
            if self.agent.name == room.world.agents["reviewer"].name:
                raise RuntimeError("cannot tell")
            return await addressed_by(self, session, event)

        monkeypatch.setattr(AgentRecipient, "addressed_by", failing)

        told = await room.send_file("alice", "app.log", at=10, thread=answer)

        assert await room.reached(told) == set()


class TestAgentsDoNotSetEachOtherOff:
    async def test_an_agent_reply_in_a_thread_reaches_no_other_agent(
        self, room: Journey
    ) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)
        await room.say("alice", "@reviewer thoughts?", at=10, thread=answer)

        told = await room.say("reviewer", "Looks right to me", at=20, thread=answer)

        assert await room.reached(told) == set()

    async def test_switchs_own_notices_reach_nobody(self, room: Journey) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)

        told = await room.say(
            "helper",
            "Starting a session…",
            at=10,
            thread=answer,
            **{AUTO_REPLY_FLAG: True},
        )

        assert await room.reached(told) == set()


class TestReviewFixesThroughTheClients:
    async def test_a_follow_up_gets_the_unavailable_notice_a_mention_gets(
        self, room: Journey
    ) -> None:
        # The agents here have no session. A mention is told so, and so is a
        # follow-up that reaches the agent.
        await room.say("alice", "@helper what does just up do?", at=0)
        [after_mention] = await room.auto_replies("helper")
        answer = await room.post("helper", "It starts the stack", at=5)

        told = await room.say("alice", "why two database roles?", at=30, thread=answer)

        assert await room.reached(told) == {"helper"}
        assert await room.auto_replies("helper") == [after_mention, after_mention]

    async def test_a_follow_up_with_an_email_address_in_it(self, room: Journey) -> None:
        answer = await room.post("helper", "Who should I send it to?", at=0)

        told = await room.say(
            "alice", "send it to ops@example.com", at=30, thread=answer
        )

        assert await room.reached(told) == {"helper"}

    async def test_switching_agents_ends_the_exchange(self, room: Journey) -> None:
        await room.say("alice", "@helper do X", at=0)
        await room.post("helper", "Done X", at=10)
        await room.say("alice", "@reviewer check Y", at=20)

        told = await room.say("alice", "it's in PR 12", at=30)

        assert await room.reached(told) == set()


class TestReadOnceForTheRoom:
    """What the rules read is read once per message, whatever the number of
    agents, and not at all when the room's settings or a mention settle it."""

    def _count(self, room: Journey) -> dict[str, int]:
        store = room.process.router._conversation.message_store
        calls = {"thread": 0, "channel": 0}
        thread, channel = (
            store.list_thread_newest_first,
            store.list_top_level_newest_first,
        )

        async def counted_thread(*args: Any, **kwargs: Any) -> Any:
            calls["thread"] += 1
            return await thread(*args, **kwargs)

        async def counted_channel(*args: Any, **kwargs: Any) -> Any:
            calls["channel"] += 1
            return await channel(*args, **kwargs)

        store.list_thread_newest_first = counted_thread  # type: ignore[method-assign]
        store.list_top_level_newest_first = counted_channel  # type: ignore[method-assign]
        return calls

    async def test_one_read_for_every_agent_in_the_room(self, room: Journey) -> None:
        answer = await room.post("helper", "It starts the stack", at=0)
        calls = self._count(room)

        await room.say("alice", "why?", at=10, thread=answer)
        await room.say("alice", "morning all", at=20)

        assert calls == {"thread": 1, "channel": 1}

    async def test_none_when_follow_ups_are_off(self, room: Journey) -> None:
        await room.command("alice", "follow-ups", "off", at=0)
        calls = self._count(room)

        await room.say("bob", "anyone know why the deploy failed?", at=10)

        assert calls == {"thread": 0, "channel": 0}

    async def test_none_for_a_mention(self, room: Journey) -> None:
        calls = self._count(room)

        await room.say("alice", "@helper what does just up do?", at=0)
        await room.say("alice", "cc @bob", at=10)

        assert calls == {"thread": 0, "channel": 0}
