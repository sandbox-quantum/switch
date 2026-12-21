"""A Signal chat is the lobby, end to end through signal-cli's HTTP daemon.

Signal has no bot API: Switch reaches a Signal account through signal-cli's
daemon, an event stream per account and JSON-RPC calls to send. This drives
the genuine path in both of a connection's modes: one an admin connects to a
daemon their workspace runs (its address, secret and account checked against
the daemon as the form does), and one on the server's own daemon, handed to
the bridge as it starts the way the official app's installer does. Under it
are the real bridge lifecycle, the Signal adapter and its daemon client, and
`CollaborationCore`, down to the rows in Postgres under the restricted role.
Only signal-cli is faked, behind a real HTTP server, so what is asserted of
it is what signal-cli would be asked to do.

What it asserts is what a Signal connection promises:

- Nothing is relayed until the account's phone sends the code Switch shows
  to Note to Self: not stored, not greeted, nobody remembered. A connection
  stored by an earlier release stays paused, and says so.
- A stranger is greeted at most once a day, never gets a room, and nothing
  they wrote is kept; the phone's own contacts are never greeted; and the
  greetings stop at the daily cap.
- A person who links their Signal account from the chat and has a
  switch-buddy gets a direct room with only the buddy; what they write lands
  there, replies go back to their ACI, and their phone number is stored
  nowhere.
- A group becomes a room when a linked member adds the account to it; a group
  a stranger adds it to is left.
- A single-choice card is a poll, and a vote answers it, once.
- A restart loses no message and doubles none.
- A recipient Signal no longer has is a refusal the room is told of once; a
  rate limit only delays the reply; a long reply is split; a file goes as an
  attachment.
- Disconnecting a connection on the server's daemon deletes the account
  there; a workspace's own daemon is left alone.
- An account made without a phone number works throughout, by its ACI.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from switch_core.bridges.agent.protocol.agent_connections import ClientDeclaration
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal.adapter import (
    AccountHolder,
    SignalAdapter,
    SignalConnectionConfig,
)
from switch_core.bridges.collaboration.signal.daemon import SignalDaemon
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ApprovalRequest,
    Client,
    CollaborationBridge,
    ExternalUser,
    Message,
    MessagingEventReceipt,
    Room,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    ApprovalOption,
)
from switch_core.tenant_context import tenant_scope
from tests.integration.conftest import Harness, SessionEnv, wire_admin_client
from tests.integration.test_whatsapp_lobby_e2e import (
    _buddy,
    _eventually,
    _member,
    _organisation,
    _scoped,
)
from tests.switch_core.bridges.collaboration.signal_fakes import (
    DAEMON_SECRET,
    FakeSignalCli,
    served_over_http,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.collaboration_bridges,
    pytest.mark.asyncio(loop_scope="session"),
]

#: The team's Signal account, kept for Switch.
ACCOUNT = "0b6c1a52-1d3c-4f0e-9a51-6f1b2a3c4d5e"
NUMBER = "+15550100001"

GROUP = "dGVhbS1ncm91cC1vbmU="
OTHER_GROUP = "c3RyYW5nZXJzLWdyb3Vw"


class _Person(NamedTuple):
    """Someone with a Signal account, as signal-cli names them."""

    aci: str
    number: str
    name: str


ADA = _Person("aaaaaaaa-1111-4111-8111-111111111111", "+15550100002", "Ada Lovelace")
#: Whose Signal profile name is his phone number.
BOB = _Person("bbbbbbbb-2222-4222-8222-222222222222", "+15550100003", "+1 555 0100 003")
STRANGER = _Person(
    "cccccccc-3333-4333-8333-333333333333", "+15550100004", "Sam Stranger"
)
#: In the phone's own contacts.
FRIEND = _Person("dddddddd-4444-4444-8444-444444444444", "+15550100005", "Fran Friend")

#: How many strangers a bridge greets in a day.
DAILY_GREETINGS = 20


class _Signal:
    """One Signal connection in an organisation of its own, and the daemon
    behind it."""

    def __init__(
        self,
        harness: Harness,
        fake: FakeSignalCli,
        mode: str,
        tenant_id: str,
        bridge_id: str,
    ) -> None:
        self.harness = harness
        self.fake = fake
        self.mode = mode
        self.tenant_id = tenant_id
        self.bridge_id = bridge_id

    @property
    def lifecycle(self) -> CollaborationBridgeLifecycleService:
        lifecycle = self.harness.collab_lifecycle
        assert isinstance(lifecycle, CollaborationBridgeLifecycleService)
        return lifecycle

    def envelope(
        self, person: _Person, text: str | None, **data: Any
    ) -> dict[str, Any]:
        """What signal-cli reads off the wire for `person` sending `text`,
        their number included, as it is for anyone whose number it knows."""
        envelope = self.fake.message(person.aci, text, name=person.name, **data)
        envelope["source"] = person.number
        envelope["sourceNumber"] = person.number
        return envelope

    def deliver(self, person: _Person, text: str | None, **data: Any) -> str:
        """`person` sending `text` to the account; the message's ref."""
        envelope = self.envelope(person, text, **data)
        self.fake.deliver(ACCOUNT, envelope)
        return f"{envelope['timestamp']}:{person.aci}"

    async def say(self, person: _Person, text: str, *, group: str | None = None) -> str:
        """`person` writing `text`, in their direct chat with the account or
        in `group`; returns once the bridge has handled it."""
        ref = self.deliver(person, text, group_id=group)
        await self.handled(f"group.{group}" if group else person.aci, ref)
        return ref

    async def handled(self, channel_id: str, ref: str) -> None:
        source = f"{self.bridge_id}\x1f{channel_id}\x1f{ref}"

        async def done() -> bool:
            receipts = await self.scoped(
                select(MessagingEventReceipt).where(
                    MessagingEventReceipt.platform == "signal",
                    MessagingEventReceipt.external_event_id == source,
                )
            )
            return len(receipts) == 1 and receipts[0].handled_at is not None

        await _eventually(done, f"Signal message {ref} to be handled")

    async def state(self) -> dict[str, Any]:
        (state,) = await self.scoped(
            select(CollaborationBridge.adapter_state).where(
                CollaborationBridge.id == self.bridge_id
            )
        )
        return state or {}

    async def code(self) -> str:
        """The code the account's phone is to send, as Switch shows it."""

        async def issued() -> bool:
            return "confirmation" in await self.state()

        await _eventually(issued, "a confirmation code to be issued")
        return str((await self.state())["confirmation"]["code"])

    async def confirm(self) -> None:
        """The phone sending the code to Note to Self."""
        self.fake.deliver(ACCOUNT, self.fake.note_to_self(ACCOUNT, await self.code()))

        async def confirmed() -> bool:
            return bool((await self.state())["confirmation"].get("confirmed_at"))

        await _eventually(confirmed, "the account to be confirmed")

    async def attention(self) -> str | None:
        """What a workspace admin is told the connection needs, as the
        collaborations page reads it."""
        with tenant_scope(self.tenant_id):
            adapter = self.lifecycle.get_adapter(self.bridge_id)
        assert adapter is not None
        return await adapter.attention()

    async def restart(self) -> None:
        """Stop the bridge, as a process going down does, and start it again
        from its stored row."""
        await self.lifecycle.stop(self.bridge_id)
        await self.start()

    async def start(self) -> None:
        await self.lifecycle.start(self.bridge_id)

        async def listening() -> bool:
            return self.lifecycle.is_connected(self.bridge_id) and self.fake.connected(
                ACCOUNT
            )

        await _eventually(listening, "the Signal bridge to listen again")

    async def scoped(self, query: Any) -> list[Any]:
        return await _scoped(self.harness, self.tenant_id, query)

    async def rooms(self) -> list[Room]:
        return await self.scoped(select(Room).where(Room.bridge_id == self.bridge_id))

    async def room_for(self, channel_id: str) -> Room | None:
        rooms = [r for r in await self.rooms() if r.external_channel_id == channel_id]
        return rooms[0] if rooms else None

    async def account(self, person: _Person) -> ExternalUser | None:
        accounts = await self.scoped(
            select(ExternalUser).where(
                ExternalUser.bridge_id == self.bridge_id,
                ExternalUser.external_user_id == person.aci,
            )
        )
        return accounts[0] if accounts else None

    async def said_in(self, room: Room) -> list[str]:
        """What is in `room`, in order."""
        return [
            body
            for body in await self.scoped(
                select(Message.body)
                .where(Message.room_id == room.id)
                .order_by(Message.seq)
            )
            if body is not None
        ]

    def sends_to(self, person: _Person) -> list[dict[str, Any]]:
        return [s for s in self.fake.sent("send") if s.get("recipient") == [person.aci]]

    def texts_to(self, person: _Person) -> list[str]:
        return [str(s.get("message")) for s in self.sends_to(person)]


async def _bodies(harness: Harness, tenant_id: str) -> list[str]:
    return [
        body
        for body in await _scoped(harness, tenant_id, select(Message.body))
        if body is not None
    ]


async def _stored_text(sig: _Signal) -> list[str]:
    """Everything Switch keeps that a room, an agent or a workspace member
    could read a person by."""
    texts: list[str] = []
    for message in await sig.scoped(select(Message)):
        texts.extend(
            [
                message.body or "",
                message.formatted_body or "",
                message.sender_name or "",
                json.dumps(message.content),
            ]
        )
    for room in await sig.rooms():
        texts.extend([room.name, room.description])
    for account in await sig.scoped(select(ExternalUser)):
        texts.append(account.external_username)
    for client in await sig.scoped(select(Client)):
        texts.append(client.display_name)
    return texts


def _number_pattern(number: str) -> re.Pattern[str]:
    """`number` however it is written: spaced, dashed or bracketed."""
    return re.compile(r"[\s().-]*".join(re.escape(d) for d in number.lstrip("+")))


async def _link_code(sig: _Signal, person: _Person, user_id: str) -> str:
    """The code Switch shows `user_id` for linking `person`'s Signal account,
    as Settings → Messaging apps asks for one."""
    factory: Any = sig.harness.session_factory
    store = ExternalUserStore()
    with tenant_scope(sig.tenant_id):
        async with tenant_session(factory, sig.tenant_id) as session:
            account = await store.get_by_external_id(session, sig.bridge_id, person.aci)
            assert account is not None, "the person has not written to Switch yet"
            request = await store.request_link(
                session, account, switch_user_id=user_id, requested_by_user_id=user_id
            )
            code, _expires = await store.issue_link_code(session, request)
            await session.commit()
    return code


async def _link(sig: _Signal, person: _Person, user_id: str) -> None:
    """`person` writing to the account, which is how Switch first comes to
    know them, then linking their Signal account to `user_id` from the chat
    with the code Switch showed them."""
    await sig.say(person, "hello")
    code = await _link_code(sig, person, user_id)
    sig.deliver(person, f"!link-account {code}")

    async def linked() -> bool:
        return any("Linked this Signal account" in t for t in sig.texts_to(person))

    await _eventually(linked, f"{person.name}'s Signal account to be linked")


async def _linked_with_a_buddy(sig: _Signal) -> tuple[str, Room]:
    """Ada linked from the chat, with a switch-buddy, and the room her first
    message after linking made: the buddy's id and the room."""
    ada_id = await _member(sig.harness, sig.tenant_id, "ada")
    buddy_id = await _buddy(sig.harness, sig.tenant_id, ada_id, "switch-buddy-ada")
    await sig.confirm()
    await _link(sig, ADA, ada_id)
    await sig.say(ADA, "hi buddy")
    (room,) = await sig.rooms()
    return buddy_id, room


async def _start_clients(sig: _Signal, session_env: SessionEnv, buddy_id: str) -> None:
    """The buddy's client, and Switch's own, which tells a room a message
    never reached Signal."""
    harness = sig.harness
    await wire_admin_client(harness, session_env)
    await harness.client_lifecycle.start_all()

    async def running() -> bool:
        return (
            harness.client_lifecycle.get_tenant_agent(buddy_id, sig.tenant_id)
            is not None
        )

    await _eventually(running, "the buddy's client to start")
    buddy = harness.client_lifecycle.get_tenant_agent(buddy_id, sig.tenant_id)
    assert buddy is not None
    await buddy.wait_ready()


async def _reply(sig: _Signal, buddy_id: str, room: Room, text: str) -> None:
    """The buddy answering in its room, as its session would."""
    with tenant_scope(sig.tenant_id):
        await sig.harness.protocol.send_message(buddy_id, room.id, text)


async def _notices(sig: _Signal, room: Room) -> list[str]:
    """What the room was told about replies that never reached Signal."""
    return [b for b in await sig.said_in(room) if "reach Signal" in b]


def _sent(sig: _Signal, person: _Person, text: str) -> Callable[[], Awaitable[bool]]:
    """Whether signal-cli took a message to `person` with `text` in it."""

    async def check() -> bool:
        return any(
            params.get("recipient") == [person.aci]
            and text in str(params.get("message"))
            for params, _result in sig.fake.answered("send")
        )

    return check


def _tried(sig: _Signal, person: _Person, text: str) -> list[dict[str, Any]]:
    """Every attempt to send `person` a message with `text` in it."""
    return [s for s in sig.sends_to(person) if text in str(s.get("message"))]


def _refused_for(person: _Person, kind: str, **extra: Any) -> tuple[int, str, Any]:
    """signal-cli's error for a send every recipient of which failed."""
    code = -5 if kind == "RATE_LIMIT_FAILURE" else -1
    result = {
        "recipientAddress": {"uuid": person.aci, "number": None, "username": None},
        "type": kind,
        **extra,
    }
    return (code, "Failed to send message", {"response": {"results": [result]}})


@pytest.fixture(params=["own", "shared"])
def mode(request: pytest.FixtureRequest) -> str:
    """How the connection reaches its daemon: one its workspace runs, or
    the server's own."""
    return str(request.param)


@pytest.fixture
def number() -> str | None:
    """The account's phone number; None for one made without."""
    return NUMBER


@pytest_asyncio.fixture(loop_scope="session")
async def signal(
    harness: Harness,
    session_env: SessionEnv,
    mode: str,
    number: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Signal]:
    """A Signal connection registered and listening in a new organisation,
    unconfirmed, on a signal-cli daemon served over HTTP."""
    lifecycle = harness.collab_lifecycle
    assert isinstance(lifecycle, CollaborationBridgeLifecycleService)
    # The daemon listens on loopback, which a workspace's daemon may reach
    # only where the operator allows it.
    monkeypatch.setattr(
        session_env.config, "outbound_allowed_private_hosts", "127.0.0.1"
    )
    # The server's daemons are remembered process-wide, and an earlier test's
    # may have had the port this one's has now.
    monkeypatch.setattr(daemon_module, "_server_daemons", {})
    lifecycle.register_adapter("signal", SignalAdapter, SignalConnectionConfig)
    fake = FakeSignalCli()
    fake.add_account(ACCOUNT, number)
    async with served_over_http(fake) as url:
        server_daemon: SignalDaemon | None = None
        config: dict[str, object]
        if mode == "shared":
            server_daemon = SignalDaemon.for_server(url, DAEMON_SECRET)
            handed = server_daemon

            async def holder_of(
                tenant_id: str, account: str, bridge_id: str
            ) -> AccountHolder:
                return "this_connection"

            def attach(adapter: PlatformAdapter) -> None:
                if isinstance(adapter, SignalAdapter):
                    adapter.attach_shared_connection(handed)
                    adapter.set_install_check(holder_of)

            lifecycle.add_bridge_starting_listener(attach)
            config = {"event_delivery": "shared", "account": ACCOUNT}
            if number is not None:
                config["number"] = number
        else:
            config = {
                "event_delivery": "own_connection",
                "daemon_url": url,
                "daemon_secret": DAEMON_SECRET,
                "account": number or ACCOUNT,
            }

        tenant_id, _admin_id = await _organisation(harness)
        # This process takes its share of the work, as `main` does at boot,
        # so the bridge registered next is held and listening here.
        await harness.ownership.start()
        with tenant_scope(tenant_id):
            bridge = await lifecycle.register(
                bridge_type="signal",
                display_name="Signal",
                connection_config=config,
                channel_creation_enabled=False,
                preconfigured=False,
            )
        assert lifecycle.holds(bridge.id)

        async def listening() -> bool:
            return lifecycle.is_connected(bridge.id) and fake.connected(ACCOUNT)

        await _eventually(listening, "the Signal bridge to listen")
        try:
            yield _Signal(harness, fake, mode, tenant_id, bridge.id)
        finally:
            await lifecycle.stop(bridge.id)
            if server_daemon is not None:
                await server_daemon.aclose()


async def test_nothing_is_relayed_until_the_phone_sends_the_code(
    signal: _Signal,
) -> None:
    sig = signal
    code = await sig.code()
    assert sig.fake.connected(ACCOUNT)
    attention = await sig.attention()
    assert attention is not None
    assert f"send {code} to Note to Self" in attention

    # Anyone writing now is dropped: nothing stored, nobody greeted, nobody
    # remembered. A wrong code, or the right one sent to someone else, is
    # not a confirmation.
    sig.deliver(STRANGER, "hello, anyone there?")
    sig.deliver(ADA, "is this Switch?")
    sig.fake.deliver(ACCOUNT, sig.fake.note_to_self(ACCOUNT, "000000"))
    wrong = sig.fake.note_to_self(ACCOUNT, code)
    wrong["syncMessage"]["sentMessage"]["destinationUuid"] = FRIEND.aci
    wrong["syncMessage"]["sentMessage"]["destination"] = FRIEND.number
    wrong["syncMessage"]["sentMessage"]["destinationNumber"] = FRIEND.number
    sig.fake.deliver(ACCOUNT, wrong)
    # The stream is read in order, so once the code confirms the account
    # everything before it has been dealt with.
    await sig.confirm()

    assert sig.fake.sent("send") == []
    assert await sig.rooms() == []
    assert await sig.account(STRANGER) is None
    assert await sig.account(ADA) is None
    assert await sig.scoped(select(MessagingEventReceipt)) == []
    for tenant in (sig.tenant_id, TENANT_ZERO_ID):
        bodies = await _bodies(sig.harness, tenant)
        assert "hello, anyone there?" not in bodies
        assert "is this Switch?" not in bodies
    assert await sig.attention() is None

    # From the code on, the account is Switch's.
    ref = await sig.say(STRANGER, "hello again")

    (greeting,) = sig.sends_to(STRANGER)
    assert "Hi, I'm Switch" in greeting["message"]
    assert f"{greeting['quoteTimestamp']}:{greeting['quoteAuthor']}" == ref


@pytest.mark.parametrize("mode", ["own"])
async def test_a_connection_from_an_earlier_release_stays_paused(
    signal: _Signal,
) -> None:
    """One set up to link someone's own phone, behind an allow-list this
    release no longer has, would answer every personal contact: it runs
    nothing, confirmed or not, until an admin connects Signal again."""
    sig = signal
    await sig.confirm()
    await sig.lifecycle.stop(sig.bridge_id)
    (stored,) = await sig.scoped(
        select(CollaborationBridge.connection_config).where(
            CollaborationBridge.id == sig.bridge_id
        )
    )
    earlier = {
        key: value
        for key, value in stored.items()
        if key not in ("event_delivery", "number")
    } | {"allowed_senders": [ADA.number]}
    factory: Any = sig.harness.session_factory
    with tenant_scope(sig.tenant_id):
        async with tenant_session(factory, sig.tenant_id) as session:
            await session.execute(
                update(CollaborationBridge)
                .where(CollaborationBridge.id == sig.bridge_id)
                .values(connection_config=earlier)
            )
            await session.commit()
    streams = len(sig.fake.stream_requests)

    await sig.lifecycle.start(sig.bridge_id)

    async def started() -> bool:
        return sig.lifecycle.is_connected(sig.bridge_id)

    await _eventually(started, "the earlier release's connection to start")
    attention = await sig.attention()
    assert attention is not None
    assert "set up before that and is paused" in attention
    assert "connect Signal again" in attention
    sig.deliver(ADA, "are you there?")
    # Long past the moment a stream would have opened.
    await asyncio.sleep(1.0)
    assert len(sig.fake.stream_requests) == streams
    assert not sig.fake.connected(ACCOUNT)
    assert sig.fake.sent("send") == []


async def test_a_stranger_is_greeted_once_and_never_gets_a_room(
    signal: _Signal,
) -> None:
    sig = signal
    sig.fake.accounts[ACCOUNT].contacts = [
        {"number": FRIEND.number, "uuid": FRIEND.aci, "name": FRIEND.name}
    ]
    await sig.confirm()

    ref = await sig.say(STRANGER, "hello from a stranger")

    (hello,) = sig.sends_to(STRANGER)
    assert "Hi, I'm Switch" in hello["message"]
    assert "isn't linked to a Switch account" in hello["message"]
    assert f"{hello['quoteTimestamp']}:{hello['quoteAuthor']}" == ref
    assert await sig.rooms() == []
    account = await sig.account(STRANGER)
    assert account is not None
    assert not _number_pattern(STRANGER.number).search(account.external_username)

    # Within the day a second message is told nothing more, and still makes
    # no room.
    await sig.say(STRANGER, "still nobody answering?")

    assert len(sig.sends_to(STRANGER)) == 1
    assert await sig.rooms() == []

    # Someone in the phone's own contacts knows its owner, and is never
    # greeted by a bot on their friend's number.
    await sig.say(FRIEND, "hey, is this your new number?")

    assert sig.sends_to(FRIEND) == []
    assert await sig.rooms() == []
    for tenant in (sig.tenant_id, TENANT_ZERO_ID):
        bodies = await _bodies(sig.harness, tenant)
        assert "hello from a stranger" not in bodies
        assert "still nobody answering?" not in bodies
        assert "hey, is this your new number?" not in bodies


async def test_strangers_are_greeted_up_to_the_daily_cap(signal: _Signal) -> None:
    """Anyone may write to the number, and each greeting is a message from
    the team's account, so a day's greetings are capped."""
    sig = signal
    await sig.confirm()
    strangers = [
        _Person(
            f"eeeeeeee-0000-4000-8000-{i:012d}",
            f"+1555020{i:04d}",
            f"Stranger {i}",
        )
        for i in range(DAILY_GREETINGS + 1)
    ]

    for stranger in strangers:
        await sig.say(stranger, "hello?")

    greeted = [s for s in strangers if sig.sends_to(s)]
    assert greeted == strangers[:DAILY_GREETINGS]
    assert all(len(sig.sends_to(s)) == 1 for s in greeted)
    assert await sig.rooms() == []


async def test_a_linked_person_with_a_buddy_gets_a_room_and_replies(
    signal: _Signal, session_env: SessionEnv
) -> None:
    sig = signal
    ada_id = await _member(sig.harness, sig.tenant_id, "ada")
    buddy_id = await _buddy(sig.harness, sig.tenant_id, ada_id, "switch-buddy-ada")
    await sig.confirm()

    # Her first message is answered with the hello, and is how Switch first
    # comes to know her.
    await sig.say(ADA, "hello")

    (hello,) = sig.texts_to(ADA)
    assert "Hi, I'm Switch" in hello
    assert await sig.rooms() == []

    code = await _link_code(sig, ADA, ada_id)
    sig.deliver(ADA, f"!link-account {code}")

    async def linked() -> bool:
        return any("Linked this Signal account" in t for t in sig.texts_to(ADA))

    await _eventually(linked, "Ada's Signal account to be linked")
    assert await sig.rooms() == []

    await sig.say(ADA, "hi buddy")
    await sig.say(ADA, "how are you?")

    (room,) = await sig.rooms()
    assert room.external_channel_id == ADA.aci
    assert room.channel_type == "direct"
    assert room.owner_id == ada_id
    factory: Any = sig.harness.session_factory
    with tenant_scope(sig.tenant_id):
        async with tenant_session(factory, sig.tenant_id) as session:
            assert await RoomStore().get_agent_ids(session, room.id) == [buddy_id]
    said = await sig.said_in(room)
    assert said.index("hi buddy") < said.index("how are you?")
    # She is no stranger now: nothing tells her to link again.
    assert [t for t in sig.texts_to(ADA) if "Hi, I'm Switch" in t] == [hello]

    await _start_clients(sig, session_env, buddy_id)
    await _reply(sig, buddy_id, room, "hello Ada")

    await _eventually(_sent(sig, ADA, "hello Ada"), "the buddy's reply to go out")
    (reply,) = _tried(sig, ADA, "hello Ada")
    assert reply["recipient"] == [ADA.aci]
    assert reply["account"] == ACCOUNT
    assert "switch-buddy-ada" in reply["message"]

    # Her number came with every message she sent, and is kept nowhere.
    pattern = _number_pattern(ADA.number)
    assert not [t for t in await _stored_text(sig) if pattern.search(t)]


async def test_a_group_becomes_a_room_only_when_a_linked_member_adds_the_account(
    signal: _Signal,
) -> None:
    sig = signal
    ada_id = await _member(sig.harness, sig.tenant_id, "ada")
    await sig.confirm()
    await _link(sig, ADA, ada_id)

    # Ada adds the account to her team's group.
    sig.fake.group(ACCOUNT, GROUP, members=[ADA.aci, BOB.aci], name="Team")
    sig.deliver(ADA, None, group_id=GROUP, group_type="UPDATE")

    async def bridged() -> bool:
        return await sig.room_for(f"group.{GROUP}") is not None

    await _eventually(bridged, "the group Ada added the account to to be a room")
    await sig.say(ADA, "hello team", group=GROUP)
    await sig.say(BOB, "hi from bob", group=GROUP)

    room = await sig.room_for(f"group.{GROUP}")
    assert room is not None
    assert "Team" in room.name
    said = await sig.said_in(room)
    assert "hello team" in said
    assert "hi from bob" in said

    # A stranger adding the account to a group of theirs: it leaves, and
    # the group is no room.
    sig.fake.group(ACCOUNT, OTHER_GROUP, members=[STRANGER.aci], name="Strangers")
    sig.deliver(STRANGER, None, group_id=OTHER_GROUP, group_type="UPDATE")

    async def left() -> bool:
        return {"account": ACCOUNT, "groupId": OTHER_GROUP} in sig.fake.sent(
            "quitGroup"
        )

    await _eventually(left, "the account to leave the stranger's group")
    assert not sig.fake.accounts[ACCOUNT].groups[OTHER_GROUP]["isMember"]
    assert await sig.room_for(f"group.{OTHER_GROUP}") is None
    assert [r.external_channel_id for r in await sig.rooms()] == [f"group.{GROUP}"]
    assert {"account": ACCOUNT, "groupId": GROUP} not in sig.fake.sent("quitGroup")

    # Bob's profile name is his number, and neither is kept.
    for person in (ADA, BOB):
        pattern = _number_pattern(person.number)
        assert not [t for t in await _stored_text(sig) if pattern.search(t)]


@asynccontextmanager
async def _card_ready(
    sig: _Signal, session_env: SessionEnv
) -> AsyncIterator[tuple[str, Room]]:
    """Ada's buddy room, with the buddy's session connected, as one must be
    for its card to be answerable, and the session activity it reports
    announced to the bridge as it changes."""
    buddy_id, room = await _linked_with_a_buddy(sig)
    await _start_clients(sig, session_env, buddy_id)
    sig.harness.protocol.connections.open(
        agent_id=buddy_id,
        connection_id="buddy-session",
        scope="all",
        delivery_filter="addressed",
        spawn_capable=False,
        position={OWN_EVENTS: 0},
        declaration=ClientDeclaration(),
        expected_generation=None,
    )
    # Not started by the harness, which reports no session activity anywhere
    # else; the bridge's publisher is subscribed to it.
    listener = sig.lifecycle._session_activity_listener
    await listener.start()
    try:
        yield buddy_id, room
    finally:
        await listener.stop()


async def _ask(sig: _Signal, buddy_id: str, room: Room, request_id: str) -> None:
    """The buddy's session asking Ada to approve something, as its host
    reports it."""
    with tenant_scope(sig.tenant_id):
        await AgentSessionActivityService(
            sig.harness.session_factory,  # type: ignore[arg-type]
            None,
        ).open_approval(
            buddy_id,
            "session-1",
            request_id=request_id,
            turn_id=f"turn-{request_id}",
            kind="approval",
            title="Deploy to staging?",
            detail=None,
            options=[
                ApprovalOption(id="yes", label="Yes", decision="accept"),
                ApprovalOption(id="no", label="No", decision="decline"),
            ],
            questions=[],
            room_id=room.id,
            thread_id=None,
            expires_at=None,
        )


async def _poll(sig: _Signal, count: int) -> int:
    """The timestamp of the `count`th poll sent to Ada, as her phone shows it."""

    async def polled() -> bool:
        return len(sig.fake.answered("sendPollCreate")) >= count

    await _eventually(polled, f"poll {count} to be sent")
    params, result = sig.fake.answered("sendPollCreate")[count - 1]
    assert params["recipient"] == [ADA.aci]
    assert params["question"] == "Deploy to staging?"
    assert len(params["option"]) == 2
    assert "Yes" in params["option"][0]
    assert "No" in params["option"][1]
    assert params["noMulti"] is True
    return int(result["timestamp"])


def _vote(sig: _Signal, poll: int, option: int, count: int) -> None:
    """Ada voting on the account's poll sent at `poll`."""
    sig.deliver(
        ADA,
        None,
        pollVote={
            "authorUuid": ACCOUNT,
            "targetSentTimestamp": poll,
            "optionIndexes": [option],
            "voteCount": count,
        },
    )


async def _request(sig: _Signal, buddy_id: str, request_id: str) -> ApprovalRequest:
    (row,) = await sig.scoped(
        select(ApprovalRequest).where(
            ApprovalRequest.agent_id == buddy_id,
            ApprovalRequest.request_id == request_id,
        )
    )
    assert isinstance(row, ApprovalRequest)
    return row


async def test_a_single_choice_card_is_a_poll_and_a_vote_settles_it(
    signal: _Signal, session_env: SessionEnv
) -> None:
    sig = signal
    async with _card_ready(sig, session_env) as (buddy_id, room):
        await _ask(sig, buddy_id, room, "req-1")

        poll = await _poll(sig, 1)
        assert any("Deploy to staging?" in t for t in sig.texts_to(ADA))
        before = len(sig.sends_to(ADA))

        _vote(sig, poll, option=0, count=1)

        async def answered() -> bool:
            return (await _request(sig, buddy_id, "req-1")).state == "answered"

        await _eventually(answered, "the card to be answered")

        async def closed() -> bool:
            return bool(sig.fake.sent("sendPollTerminate"))

        await _eventually(closed, "the poll to be closed")
        row = await _request(sig, buddy_id, "req-1")
        assert row.answer == "yes"
        (terminated,) = sig.fake.sent("sendPollTerminate")
        assert terminated["pollTimestamp"] == poll
        assert terminated["recipient"] == [ADA.aci]
        (outcome,) = [t for t in sig.texts_to(ADA)[before:] if "request A1" in t]
        assert "Approved by you · Yes · request A1" in outcome

        # Voting again changes nothing: the card was settled once.
        _vote(sig, poll, option=1, count=2)
        await sig.say(ADA, "thanks")

        row = await _request(sig, buddy_id, "req-1")
        assert (row.state, row.answer) == ("answered", "yes")
        assert len(sig.fake.sent("sendPollTerminate")) == 1
        assert [t for t in sig.texts_to(ADA)[before:] if "request A1" in t] == [outcome]


async def test_a_vote_after_a_restart_finds_its_card_by_its_post(
    signal: _Signal, session_env: SessionEnv
) -> None:
    """Which card a poll is lives only in the adapter's memory; after a
    restart the vote is found by the poll it was cast on, the card's post."""
    sig = signal
    async with _card_ready(sig, session_env) as (buddy_id, room):
        await _ask(sig, buddy_id, room, "req-2")
        poll = await _poll(sig, 1)

        await sig.restart()
        _vote(sig, poll, option=0, count=1)
        await sig.say(ADA, "did that work?")

        row = await _request(sig, buddy_id, "req-2")
        assert (row.state, row.answer) == ("answered", "yes")


async def test_a_restart_loses_no_message_and_doubles_none(signal: _Signal) -> None:
    sig = signal
    _buddy_id, room = await _linked_with_a_buddy(sig)
    await sig.say(ADA, "before one")
    await sig.say(ADA, "before two")

    # Written to the stream as the process went down, never read; then two
    # more while it was down, waiting on Signal's servers.
    in_flight = [sig.envelope(ADA, f"in flight {n}") for n in ("one", "two")]
    for envelope in in_flight:
        sig.fake.deliver_in_flight(ACCOUNT, envelope)
    await sig.lifecycle.stop(sig.bridge_id)

    async def closed() -> bool:
        return not sig.fake.connected(ACCOUNT)

    await _eventually(closed, "the stream to close")
    meanwhile = [sig.deliver(ADA, f"meanwhile {n}") for n in ("one", "two")]

    await sig.start()

    for ref in [f"{e['timestamp']}:{ADA.aci}" for e in in_flight] + meanwhile:
        await sig.handled(ADA.aci, ref)
    sent = [
        "before one",
        "before two",
        "in flight one",
        "in flight two",
        "meanwhile one",
        "meanwhile two",
    ]
    assert [b for b in await sig.said_in(room) if b in sent] == sent

    # And again, with nothing new: the stream resumes after the last of them.
    await sig.restart()
    await sig.say(ADA, "after")
    sent.append("after")
    assert [b for b in await sig.said_in(room) if b in sent] == sent


async def test_what_signal_will_not_carry_is_told_in_the_room_once(
    signal: _Signal, session_env: SessionEnv
) -> None:
    sig = signal
    buddy_id, room = await _linked_with_a_buddy(sig)
    await _start_clients(sig, session_env, buddy_id)

    def told(count: int) -> Callable[[], Awaitable[bool]]:
        async def check() -> bool:
            return len(await _notices(sig, room)) == count

        return check

    # Signal no longer has Ada's account: the room is told, once, however
    # many replies it refuses, until one gets through.
    unregistered = _refused_for(ADA, "UNREGISTERED_FAILURE")
    sig.fake.answer("send", error=unregistered)
    sig.fake.answer("send", error=unregistered)
    await _reply(sig, buddy_id, room, "first reply")
    await _eventually(told(1), "the room to be told the reply was refused")
    (refused,) = await _notices(sig, room)
    assert "switch-buddy-ada's message didn't reach Signal" in refused
    assert "that Signal account no longer exists." in refused

    # The room's messages go out in order, so once the third reply is sent
    # the second has settled.
    await _reply(sig, buddy_id, room, "second reply")
    await _reply(sig, buddy_id, room, "third reply")
    await _eventually(_sent(sig, ADA, "third reply"), "the third reply to go out")
    assert len(_tried(sig, ADA, "second reply")) == 1
    assert not await _sent(sig, ADA, "second reply")()
    assert len(await _notices(sig, room)) == 1

    # A rate limit only delays a reply: it goes again after Signal's wait,
    # and the room is told nothing.
    sig.fake.answer(
        "send", error=_refused_for(ADA, "RATE_LIMIT_FAILURE", retryAfterSeconds=1)
    )
    await _reply(sig, buddy_id, room, "fourth reply")
    await _eventually(_sent(sig, ADA, "fourth reply"), "the fourth reply to go out")
    assert len(_tried(sig, ADA, "fourth reply")) == 2
    assert len(await _notices(sig, room)) == 1


async def test_a_long_reply_is_split_and_a_file_goes_as_an_attachment(
    signal: _Signal, session_env: SessionEnv
) -> None:
    sig = signal
    buddy_id, room = await _linked_with_a_buddy(sig)
    await _start_clients(sig, session_env, buddy_id)
    words = [f"word{i}" for i in range(6000)]

    await _reply(sig, buddy_id, room, " ".join(words))

    await _eventually(_sent(sig, ADA, words[-1]), "the end of the long reply")
    parts = [t for t in sig.texts_to(ADA) if re.search(r"word\d+", t)]
    assert len(parts) >= 2
    assert "switch-buddy-ada" in parts[0]
    assert re.findall(r"word\d+", "\n".join(parts)) == words

    with tenant_scope(sig.tenant_id):
        await sig.harness.protocol.send_media(
            buddy_id,
            room.id,
            [(b"quarterly numbers\n", "report.txt", "text/plain")],
            caption="the report",
        )

    async def attached() -> bool:
        return any(s.get("attachment") for s in sig.sends_to(ADA))

    await _eventually(attached, "the file to go out")
    (sent,) = [s for s in sig.sends_to(ADA) if s.get("attachment")]
    (attachment,) = sent["attachment"]
    header, _, data = attachment.partition(";base64,")
    assert header == "data:text/plain;filename=report.txt"
    assert base64.b64decode(data) == b"quarterly numbers\n"
    assert "the report" in sent["message"]


async def test_disconnecting_deletes_the_account_only_from_the_servers_daemon(
    signal: _Signal,
) -> None:
    sig = signal
    await sig.confirm()

    with tenant_scope(sig.tenant_id):
        await sig.lifecycle.remove(sig.bridge_id)

    deleted = sig.fake.sent("deleteLocalAccountData")
    if sig.mode == "shared":
        assert deleted == [{"account": ACCOUNT, "ignoreRegistered": True}]
        assert ACCOUNT not in sig.fake.accounts
    else:
        assert deleted == []
        assert ACCOUNT in sig.fake.accounts
    assert (
        await sig.scoped(
            select(CollaborationBridge).where(CollaborationBridge.id == sig.bridge_id)
        )
        == []
    )


@pytest.mark.parametrize("number", [None])
async def test_an_account_without_a_number_links_and_replies_by_its_aci(
    signal: _Signal, session_env: SessionEnv
) -> None:
    sig = signal
    (stored,) = await sig.scoped(
        select(CollaborationBridge.connection_config).where(
            CollaborationBridge.id == sig.bridge_id
        )
    )
    instructions = sig.lifecycle.link_code_instructions("signal", stored, "123456")
    assert "your team's Signal account for Switch" in instructions
    assert "+" not in instructions

    buddy_id, room = await _linked_with_a_buddy(sig)
    assert "hi buddy" in await sig.said_in(room)
    await _start_clients(sig, session_env, buddy_id)
    await _reply(sig, buddy_id, room, "hello Ada")

    await _eventually(_sent(sig, ADA, "hello Ada"), "the buddy's reply to go out")
    (reply,) = _tried(sig, ADA, "hello Ada")
    assert reply["recipient"] == [ADA.aci]
    assert reply["account"] == ACCOUNT
