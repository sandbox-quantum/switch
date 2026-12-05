"""What the bridge counts when someone reacts to a post on the platform:
whose post it was, where an agent came from, and who reacted when their chat
account is linked. Against real Postgres, so whose a post is comes from the
rows that say so."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundReaction
from switch_core.clients.admin_messages import SENDER_IS_APP_MARKER
from switch_core.db.models import (
    Agent,
    ApiKey,
    BridgeMessageMap,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Message,
    Room,
    User,
)
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.template_install_store import (
    NewInstallResource,
    TemplateInstallStore,
)
from switch_core.telemetry.attribution import chat_account_key
from switch_core.telemetry.pseudonyms import Pseudonyms
from tests.telemetry_records import RecordingSink, recording_telemetry

CHANNEL = "C-reactions"
LINKED = "U-linked"
UNLINKED = "U-stranger"


@dataclass
class _World:
    core: CollaborationCore
    sink: RecordingSink
    linked_person: str


async def _client(session: AsyncSession, kind: str) -> Client:
    client = Client(
        transport_user_id=f"@{kind}-{uuid.uuid4().hex[:8]}:test",
        display_name=kind,
        type=kind,
    )
    session.add(client)
    await session.flush()
    return client


async def _official_agent(session: AsyncSession, owner: User) -> Client:
    """An agent's client, the agent made by a run of an official template."""
    client = await _client(session, "agent")
    key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{uuid.uuid4().hex[:8]}",
        encrypted_key="",
        label="test",
        type="agent",
    )
    session.add(key)
    await session.flush()
    agent = Agent(
        name=f"agent-{uuid.uuid4().hex[:6]}",
        description="d",
        agent_type="session_addressable",
        connector_type="claude",
        integration_profile={},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=owner.id,
        metadata_={},
    )
    session.add(agent)
    await session.flush()
    await TemplateInstallStore().create(
        session,
        owner_id=owner.id,
        source="official",
        template_id="official:sprint-room",
        template_name="sprint-room",
        revision=1,
        inputs={},
        builtins={},
        resources=[
            NewInstallResource(
                key="agent", agent_id=agent.id, room_id=None, fingerprints={}
            )
        ],
    )
    return client


async def _setup(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    """A Slack bridge holding a room for CHANNEL, with a post by a person
    (`p-person`), by an agent from an official template (`p-agent`), by an
    integration speaking through a person's account (`p-app`) and one of
    Switch's own notices (`p-notice`). LINKED is a chat account one person
    has confirmed."""
    async with session_factory() as session:
        owner = User(name="ada", email=f"ada-{uuid.uuid4().hex[:6]}@test", role="user")
        session.add(owner)
        await session.flush()
        bridge_client = await _client(session, "bridge")
        person = await _client(session, "user")
        agent = await _official_agent(session, owner)
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id=LINKED,
            external_username="ada",
            client_id=person.id,
        )
        session.add(account)
        await session.flush()
        session.add(
            ExternalUserClaim(
                external_user_id=account.id,
                user_id=owner.id,
                verified_at=datetime.now(UTC),
            )
        )
        room = Room(
            transport_room_id=f"!reactions-{uuid.uuid4().hex[:8]}:test",
            name="reactions",
            description="reactions",
            bridge_id=bridge.id,
            external_channel_id=CHANNEL,
        )
        session.add(room)
        await session.flush()
        posts = {
            "p-person": (person, {}),
            "p-agent": (agent, {}),
            "p-app": (person, {SENDER_IS_APP_MARKER: True}),
            "p-notice": (bridge_client, {}),
        }
        for post, (sender, marks) in posts.items():
            await MessageStore().create(
                session,
                Message(
                    room_id=room.id,
                    transport_event_id=f"${post}",
                    sender_id=sender.transport_user_id,
                    sender_client_id=sender.id,
                    event_type="m.room.message",
                    msgtype="m.text",
                    body=post,
                    content={"msgtype": "m.text", "body": post, **marks},
                ),
                [],
            )
            session.add(
                BridgeMessageMap(
                    bridge_id=bridge.id,
                    external_channel_id=CHANNEL,
                    transport_event_id=f"${post}",
                    external_post_id=post,
                )
            )
        await session.commit()

    telemetry, sink = recording_telemetry()
    core = CollaborationCore.__new__(CollaborationCore)
    core._telemetry = telemetry
    core._linked_people = {}
    core._bridge_id = bridge.id
    core._bridge_type = "slack"
    core._bridge_tenant_id = room.tenant_id
    core._room_tenants = {room.id: room.tenant_id}
    core._channel_to_room = {CHANNEL: (room.id, room.transport_room_id)}
    core._session_factory = session_factory
    core._bridge_message_map_store = BridgeMessageMapStore()
    return _World(core=core, sink=sink, linked_person=owner.id)


def _reaction(
    post: str,
    *,
    sender: str = UNLINKED,
    reaction: str = "thumbsup",
    added: bool = True,
    channel: str = CHANNEL,
) -> InboundReaction:
    return InboundReaction(
        channel_id=channel,
        message_ref=post,
        sender_id=sender,
        reaction=reaction,
        custom=False,
        added=added,
    )


class TestWhosePost:
    async def test_a_reaction_on_an_agents_post_says_where_the_agent_came_from(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        await world.core._handle_reaction(_reaction("p-agent"))

        assert world.sink.events("message_reaction") == [
            {
                "bridge_platform": "slack",
                "reaction": "thumbsup",
                "sentiment": "positive",
                "change": "added",
                "on": "agent",
                "agent_origin": "official_template",
            }
        ]

    async def test_a_reaction_on_a_persons_post_names_no_origin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        await world.core._handle_reaction(
            _reaction("p-person", reaction="-1", added=False)
        )

        assert world.sink.events("message_reaction") == [
            {
                "bridge_platform": "slack",
                "reaction": "thumbsdown",
                "sentiment": "negative",
                "change": "removed",
                "on": "person",
            }
        ]

    async def test_integrations_and_switchs_own_notices_are_bots(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        await world.core._handle_reaction(_reaction("p-app"))
        await world.core._handle_reaction(_reaction("p-notice"))
        await world.core._handle_reaction(_reaction("p-never-relayed"))

        assert [event["on"] for event in world.sink.events("message_reaction")] == [
            "bot",
            "bot",
            "unknown",
        ]

    async def test_a_lookup_that_fails_still_counts_the_reaction(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        class _Broken:
            async def get_by_external_post_id(self, *args: object) -> None:
                raise RuntimeError("database down")

        world.core._bridge_message_map_store = _Broken()  # type: ignore[assignment]

        await world.core._handle_reaction(_reaction("p-agent"))

        assert [event["on"] for event in world.sink.events("message_reaction")] == [
            "unknown"
        ]


class TestWhoReacted:
    async def test_a_linked_reactor_is_counted_as_that_person(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        await world.core._handle_reaction(_reaction("p-agent", sender=LINKED))
        await world.core._handle_reaction(_reaction("p-agent", sender=UNLINKED))

        linked, stranger = world.sink.sent
        pseudonyms = Pseudonyms(bytes(32))
        bridge_id = world.core._bridge_id
        # The linked person's account, with their chat account's device so
        # Amplitude ties the two together; someone with no Switch account is
        # still one person, by their chat account.
        assert linked.identity == {
            "user_id": pseudonyms.of(world.linked_person).user_id,
            "switch_trust.client_id": pseudonyms.chat_device_id(
                chat_account_key(bridge_id, LINKED)
            ),
        }
        assert linked.properties["source"] == "messaging_app"
        assert stranger.identity == {
            "switch_trust.client_id": pseudonyms.chat_device_id(
                chat_account_key(bridge_id, UNLINKED)
            )
        }
        assert stranger.properties["source"] == "messaging_app"


class TestNotCounted:
    async def test_a_channel_no_room_is_bridged_to_is_not_switchs(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)

        await world.core._handle_reaction(_reaction("p-agent", channel="C-unbridged"))

        assert world.sink.sent == []

    async def test_nothing_is_read_while_telemetry_is_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        world = await _setup(session_factory)
        world.core._telemetry = None
        world.core._session_factory = None  # type: ignore[assignment]

        await world.core._handle_reaction(_reaction("p-agent"))

        assert world.sink.sent == []
