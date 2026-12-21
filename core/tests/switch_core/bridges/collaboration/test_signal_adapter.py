"""The Signal adapter against a fake signal-cli daemon, in both modes:
`own_connection` (a daemon the workspace runs, through the guarded client)
and `shared` (the server's daemon, handed over by the installer)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    ChannelNotBindable,
    RequestCard,
)
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    DirectPrompt,
    InboundAppJoin,
    InboundChannelRemoved,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundReaction,
    InboundUserJoin,
    InboundUserLeave,
    OutboundAttachment,
    PendingFile,
)
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    RequestReference,
    position_action,
)
from switch_core.bridges.collaboration.signal import adapter as adapter_module
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal.adapter import (
    AccountHolder,
    SignalAdapter,
    SignalConnectionConfig,
    _handle,
    _profile_name,
)
from switch_core.bridges.collaboration.signal.daemon import (
    SignalDaemon,
    SignalDaemonError,
)
from switch_core.bridges.collaboration.signal.formatting import (
    MENTION_MARK,
    utf16_len,
)
from switch_core.bridges.collaboration.signal.sends import (
    SignalRefused,
    SignalThrottled,
)
from switch_core.db.models import ApprovalRequest
from switch_core.gateway.collaborations import _attention, _attention_action
from switch_core.outbound import OutboundHostUnresolved, OutboundPolicy
from switch_core.session_activity.cards import approval_request
from switch_core.sessions.contract import DecidedBy

from .agent_senders import every_sender_an_agent
from .signal_fakes import DAEMON_URL, FakeSignalCli, served_over_http

ACCOUNT = "0b6c1a52-1d3c-4f0e-9a51-6f1b2a3c4d5e"
NUMBER = "+15550100001"
ALICE = "aaaaaaaa-1111-4111-8111-111111111111"
ALICE_NUMBER = "+15550100002"
BOB = "bbbbbbbb-2222-4222-8222-222222222222"
OTHER_ACCOUNT = "dddddddd-4444-4444-8444-444444444444"
STRANGER = "cccccccc-3333-4333-8333-333333333333"
GROUP = "dGVhbS1ncm91cC1vbmU="
GROUP_CHANNEL = f"group.{GROUP}"
TENANT = "t-1"
BRIDGE = "bridge-1"


class FastSignalAdapter(SignalAdapter):
    typing_every_seconds = 0.01
    typing_gives_up_seconds = 5.0
    position_save_seconds = 0.02
    stale_notice_after_seconds = 0.01
    group_sweep_after_seconds = 0.01
    first_backoff_seconds = 0.01
    max_backoff_seconds = 0.02
    hold_check_seconds = 0.01
    stream_settles_seconds = 0.05


def confirmed_state() -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {
        "confirmation": {
            "code": "123456",
            "account": ACCOUNT,
            "issued_at": now,
            "confirmed_at": now,
        }
    }


def own_config(fake: FakeSignalCli, account: str = NUMBER) -> dict[str, object]:
    return {
        "event_delivery": "own_connection",
        "daemon_url": DAEMON_URL,
        "daemon_secret": fake.secret,
        "account": account,
    }


def shared_config(number: str | None = NUMBER) -> dict[str, object]:
    return {"event_delivery": "shared", "account": ACCOUNT, "number": number}


@dataclass
class Bridge:
    adapter: FastSignalAdapter
    fake: FakeSignalCli
    bridged: set[str]
    linked: set[str]
    holds: bool = True
    messages: list[InboundMessage] = field(default_factory=list)
    commands: list[InboundCommand] = field(default_factory=list)
    app_joins: list[InboundAppJoin] = field(default_factory=list)
    user_joins: list[InboundUserJoin] = field(default_factory=list)
    leaves: list[InboundUserLeave] = field(default_factory=list)
    interactions: list[InboundInteraction] = field(default_factory=list)
    renames: list[tuple[str, str, str]] = field(default_factory=list)
    removed: list[InboundChannelRemoved] = field(default_factory=list)
    deleted: list[InboundMessageDeleted] = field(default_factory=list)
    edited: list[InboundMessageEdited] = field(default_factory=list)
    reactions: list[InboundReaction] = field(default_factory=list)
    saved: list[dict[str, object]] = field(default_factory=list)
    relayed: list[dict[str, str]] = field(default_factory=list)
    #: Who the installer says holds a shared connection's account.
    holder: AccountHolder = "this_connection"
    holder_asked: list[tuple[str, str, str]] = field(default_factory=list)

    async def holder_of(
        self, tenant_id: str, account: str, bridge_id: str
    ) -> AccountHolder:
        self.holder_asked.append((tenant_id, account, bridge_id))
        return self.holder

    def texts(self) -> list[str]:
        return [str(p.get("message")) for p in self.fake.sent("send")]


async def until(condition: Callable[[], object], timeout: float = 2.0) -> None:
    async def wait() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), timeout)


def recorder(into: list[Any]) -> Callable[[Any], Awaitable[None]]:
    async def record(item: Any) -> None:
        into.append(item)

    return record


@dataclass
class SlowStore:
    """A persister whose first save waits for `opened`, as a slow database
    would; each save is recorded as it lands."""

    landed: list[dict[str, object]] = field(default_factory=list)
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    opened: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    in_flight: int = 0
    most_in_flight: int = 0

    async def __call__(self, state: dict[str, object]) -> None:
        self.calls += 1
        first = self.calls == 1
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if first:
                self.entered.set()
                await self.opened.wait()
            self.landed.append(state)
        finally:
            self.in_flight -= 1


async def connect(
    fake: FakeSignalCli,
    *,
    config: dict[str, object] | None = None,
    state: dict[str, object] | None = None,
    bridged: tuple[str, ...] = (),
    linked: tuple[str, ...] = (ALICE,),
    listening: bool = True,
    attach: bool = True,
    daemon: SignalDaemon | None = None,
    holder: AccountHolder = "this_connection",
) -> Bridge:
    """A started adapter wired as the bridge core wires it, on `fake`.
    Own mode unless `config` says otherwise; confirmed unless `state` does.
    A shared connection is handed `daemon`, or one on `fake` itself."""
    config = own_config(fake) if config is None else config
    adapter = FastSignalAdapter(config=SignalConnectionConfig.model_validate(config))
    b = Bridge(
        adapter=adapter,
        fake=fake,
        bridged=set(bridged),
        linked=set(linked),
        holder=holder,
    )
    if config.get("event_delivery") == "shared" and attach:
        adapter.attach_shared_connection(daemon or fake.daemon())
        adapter.set_install_check(b.holder_of)
    adapter.set_tenant_id(TENANT)
    adapter.set_bridge_id(BRIDGE)
    adapter.set_listening(listening)
    adapter.set_hold_check(lambda: b.holds)
    adapter.set_outbound_policy(OutboundPolicy.parse("signal-cli.test"))

    async def linked_member(aci: str) -> bool:
        return aci in b.linked

    async def renamed(channel_id: str, old: str, new: str) -> None:
        b.renames.append((channel_id, old, new))

    adapter.set_linked_member_check(linked_member)
    adapter.set_adapter_state(confirmed_state() if state is None else state)
    adapter.set_adapter_state_persister(recorder(b.saved))
    adapter.set_member_sync_hooks(
        bridged_channels=lambda: b.bridged, request_sync=lambda ids: None
    )
    adapter.set_interaction_handler(recorder(b.interactions))
    adapter.set_user_left_handler(recorder(b.leaves))
    adapter.set_channel_rename_handler(renamed)
    adapter.set_takeback_handlers(
        on_message_deleted=recorder(b.deleted),
        on_message_edited=recorder(b.edited),
        on_channel_removed=recorder(b.removed),
    )
    adapter.set_reaction_handler(recorder(b.reactions))
    adapter.set_holder_relay(b.relayed.append)
    every_sender_an_agent(adapter)
    await adapter.start(
        on_message=recorder(b.messages),
        on_command=recorder(b.commands),
        on_agent_joined=recorder([]),
        on_user_joined=recorder(b.user_joins),
        on_app_joined=recorder(b.app_joins),
    )
    if listening and adapter._session is not None and holder == "this_connection":
        await until(lambda: fake.connected(ACCOUNT))
    return b


def _attach_as_installer(
    adapter: SignalAdapter, fake: FakeSignalCli, *, holder: AccountHolder
) -> None:
    """What the installer's bridge-starting listener hands a connection on
    the official app (`attach_if_shared`), with `holder` holding its account,
    as an erasure's copy built from the row is handed it."""

    async def holder_of(tenant_id: str, account: str, bridge_id: str) -> AccountHolder:
        return holder

    adapter.set_tenant_id(TENANT)
    adapter.set_bridge_id(BRIDGE)
    adapter.attach_shared_connection(fake.daemon())
    adapter.set_install_check(holder_of)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
    """The daemon, with the account on it. An own connection's guarded
    client is pointed at it."""
    fake = FakeSignalCli()
    fake.add_account(ACCOUNT, NUMBER)
    monkeypatch.setattr(
        daemon_module,
        "guarded_async_client",
        lambda policy, **kwargs: fake.client(**kwargs),
    )
    return fake


class Clock:
    """The adapter's monotonic clock, moved on by hand."""

    def __init__(self) -> None:
        self.ahead = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(
        adapter_module, "time", SimpleNamespace(monotonic=clock.monotonic)
    )
    return clock


def contacts_take(
    seconds: float, fake: FakeSignalCli, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each listContacts answers `seconds` after it was asked."""
    answer = fake._rpc

    def slow(body: dict[str, Any]) -> httpx.Response:
        if body["method"] == "listContacts":
            clock.ahead += seconds
        return answer(body)

    monkeypatch.setattr(fake, "_rpc", slow)


@pytest.fixture
def numberless(fake: FakeSignalCli) -> FakeSignalCli:
    """The same daemon, its account made without a phone number."""
    fake.accounts[ACCOUNT].number = None
    return fake


Open = Callable[..., Awaitable[Bridge]]


@pytest.fixture
async def running(fake: FakeSignalCli) -> AsyncIterator[Open]:
    opened: list[Bridge] = []

    async def open_bridge(**kwargs: Any) -> Bridge:
        b = await connect(fake, **kwargs)
        opened.append(b)
        return b

    yield open_bridge
    for b in opened:
        await b.adapter.stop()


def request_row(
    *labels: str,
    kind: str = "approval",
    multi: bool = False,
    state: str = "open",
    answer: str | None = None,
) -> ApprovalRequest:
    options = [{"id": f"o{i}", "label": label} for i, label in enumerate(labels)]
    return ApprovalRequest(
        agent_id="agent",
        session_id="session",
        request_id="req-1",
        turn_id="turn-1",
        kind=kind,
        title="Write the file?",
        detail=None,
        options=[{**o, "decision": "accept"} for o in options]
        if kind == "approval"
        else [],
        questions=[]
        if kind == "approval"
        else [
            {
                "id": "q1",
                "title": "Colour",
                "prompt": "Which colour should it be?",
                "options": [{**o, "description": None} for o in options],
                "multi_select": multi,
                "allow_custom_answer": False,
            }
        ],
        state=state,
        answer=answer,
        answers=None,
        expires_at=None,
    )


def card(*labels: str, kind: str = "approval", multi: bool = False) -> RequestCard:
    return RequestCard(
        approval_request(request_row(*labels, kind=kind, multi=multi), None),
        RequestReference(token="tok", handle="A1"),
    )


def settled_card() -> RequestCard:
    row = request_row("Allow", "Deny", state="answered", answer="o0")
    return RequestCard(
        approval_request(
            row, DecidedBy(actor_id="Ada", surface="signal", command_id="c-1")
        ),
        RequestReference(token="tok", handle="A1"),
        responder_external_id=ALICE,
    )


def timestamp_of(ref: str) -> int:
    return int(ref.split(":", 1)[0])


def told_mark(channel_id: str) -> str:
    """What `disappearing_told` keeps for a chat told on `BRIDGE`."""
    return hmac.new(BRIDGE.encode(), channel_id.encode(), hashlib.sha256).hexdigest()[
        :32
    ]


class TestDeclarations:
    def test_signal_is_a_buddy_chat_platform(self) -> None:
        assert SignalAdapter.direct_chats_are_buddy_chats
        assert SignalAdapter.private_notice_delivery == "direct_message"
        assert SignalAdapter.rooms_only_for_linked_members
        assert SignalAdapter.lobby_notice_every_seconds == 86_400
        assert SignalAdapter.lobby_notices_per_day == 20
        assert SignalAdapter.persists_adapter_state
        assert SignalAdapter.draws_session_activity
        assert not SignalAdapter.edits_messages
        assert SignalAdapter.docs_slug is None

    @pytest.mark.parametrize(
        "config",
        [
            {"event_delivery": "own_connection", "account": NUMBER},
            {"event_delivery": "shared", "account": ACCOUNT, "number": NUMBER},
        ],
    )
    def test_the_instructions_name_the_number(self, config: dict[str, object]) -> None:
        link = SignalAdapter.link_code_instructions("1234", config)
        assert link == (
            "Send `!link-account 1234` from that Signal account to this "
            f"connection's Signal number, {NUMBER}, in a direct chat with it."
        )
        assert NUMBER in SignalAdapter.unlink_account_instructions("ada", config)

    @pytest.mark.parametrize(
        "config",
        [
            {"event_delivery": "own_connection", "account": ACCOUNT},
            {"event_delivery": "shared", "account": ACCOUNT, "number": None},
        ],
    )
    def test_a_numberless_accounts_instructions_name_no_number(
        self, config: dict[str, object]
    ) -> None:
        link = SignalAdapter.link_code_instructions("1234", config)
        unlink = SignalAdapter.unlink_account_instructions("ada", config)
        for text in (link, unlink):
            assert "your team's Signal account for Switch" in text
            assert "+" not in text and ACCOUNT not in text


class TestInbound:
    async def test_a_direct_message_is_known_by_aci_never_by_number(
        self, running: Open
    ) -> None:
        b = await running()
        envelope = b.fake.message(ALICE, "hello")
        envelope.update(source=ALICE_NUMBER, sourceNumber=ALICE_NUMBER)
        b.fake.deliver(ACCOUNT, envelope)
        await until(lambda: b.messages)
        message = b.messages[0]
        assert message.channel_id == ALICE
        assert message.sender_id == ALICE
        assert message.channel_type == "lobby"
        assert message.sender_name == "AliceExample_aaaaaaaa"
        assert message.message_ref == f"{envelope['timestamp']}:{ALICE}"
        assert "0100002" not in message.model_dump_json()

    async def test_a_profile_name_that_is_a_number_becomes_a_tag(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "hi", name="+1 555 0100 002"))
        await until(lambda: b.messages)
        assert b.messages[0].sender_name == "signal_aaaaaaaa"
        assert b.messages[0].channel_name == "signal_aaaaaaaa"
        label = b.adapter.known_user_label(ALICE, "signal_aaaaaaaa")
        assert label.display_name == "Signal user (no profile name)"

    async def test_someone_the_phone_knows_is_named_by_their_own_profile_name(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """signal-cli's sourceName is the nickname the phone's owner gave
        someone, then their address-book name, before their profile name:
        labels only the owner was meant to see."""
        fake.accounts[ACCOUNT].contacts = [
            {
                "uuid": ALICE,
                "givenName": "Ally",
                "nickGivenName": "Late",
                "nickFamilyName": "payer",
                "profile": {"givenName": "Alice", "familyName": "Example"},
            },
            {"uuid": BOB, "givenName": "Bob plumber", "profile": None},
        ]
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "one", name="Alice Example"))
        fake.deliver(ACCOUNT, fake.message(BOB, "two", name=None))
        await until(lambda: len(b.messages) == 2)
        assert [(m.sender_name, m.channel_name) for m in b.messages] == [
            ("AliceExample_aaaaaaaa", "Alice Example"),
            ("signal_bbbbbbbb", "signal_bbbbbbbb"),
        ]

    async def test_a_contact_saved_after_the_contacts_were_read_is_named_by_their_profile(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The phone's owner saves a teammate, or nicknames someone already
        seen, after Switch last read the contacts: signal-cli's sourceName
        is that label at once, and the name still comes from their profile."""
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "first", name="Alice Example"))
        await until(lambda: b.messages)
        assert b.adapter._contacts is not None
        fake.accounts[ACCOUNT].contacts += [
            {"uuid": STRANGER, "givenName": "Dana", "familyName": "lawyer"},
            {"uuid": ALICE, "nickGivenName": "Late", "nickFamilyName": "payer"},
        ]
        fake.deliver(ACCOUNT, fake.message(STRANGER, "hello", name="Dana Smith"))
        fake.deliver(ACCOUNT, fake.message(ALICE, "again", name="Alice Example"))
        await until(lambda: len(b.messages) == 3)
        assert [e["sourceName"] for e in fake.envelopes(ACCOUNT)][-2:] == [
            "Dana lawyer",
            "Late payer",
        ]
        assert [(m.sender_name, m.channel_name) for m in b.messages[1:]] == [
            ("DanaSmith_cccccccc", "Dana Smith"),
            ("AliceExample_aaaaaaaa", "Alice Example"),
        ]
        assert "lawyer" not in str(b.adapter._handles)
        assert "payer" not in str(b.adapter._handles)

    async def test_someone_outside_the_contacts_is_asked_for_once(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        for text in ("one", "two", "three"):
            fake.deliver(ACCOUNT, fake.message(STRANGER, text, name="Dana Smith"))
        await until(lambda: len(b.messages) == 3)
        asked = [p for p in fake.sent("listContacts") if p.get("recipient")]
        assert asked == [
            {"recipient": [STRANGER], "allRecipients": True, "account": ACCOUNT}
        ]
        assert {m.sender_name for m in b.messages} == {"DanaSmith_cccccccc"}

    async def test_a_profile_that_came_back_without_a_name_is_asked_for_again_soon(
        self, running: Open, fake: FakeSignalCli, clock: Clock
    ) -> None:
        """signal-cli says nothing of a profile fetch that failed: it lists
        the person with no profile. Their name is read again shortly after,
        not hours later; a name, once read, is kept."""
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "contacts read"))
        await until(lambda: b.messages)
        fake.answer(
            "listContacts",
            result=[{"number": None, "uuid": STRANGER, "name": "", "profile": None}],
        )
        fake.deliver(ACCOUNT, fake.message(STRANGER, "one", name="Dana Smith"))
        fake.deliver(ACCOUNT, fake.message(STRANGER, "two", name="Dana Smith"))
        await until(lambda: len(b.messages) == 3)

        clock.ahead += b.adapter.contacts_retry_seconds
        fake.deliver(ACCOUNT, fake.message(STRANGER, "three", name="Dana Smith"))
        await until(lambda: len(b.messages) == 4)
        clock.ahead += b.adapter.contacts_retry_seconds
        fake.deliver(ACCOUNT, fake.message(STRANGER, "four", name="Dana Smith"))
        await until(lambda: len(b.messages) == 5)

        asked = [
            p for p in fake.sent("listContacts") if p.get("recipient") == [STRANGER]
        ]
        assert len(asked) == 2
        assert [m.sender_name for m in b.messages[1:]] == [
            "signal_cccccccc",
            "signal_cccccccc",
            "DanaSmith_cccccccc",
            "DanaSmith_cccccccc",
        ]

    @pytest.mark.parametrize(
        ("raw", "name"),
        [
            ("Bob 07700 900123", "Bob"),
            ("Bob 030/123456", "Bob"),
            ("Bob 07700\u2013900123", "Bob"),
            ("Bob 07700\u2014900123", "Bob"),
            ("Bob 0770_0900_123", "Bob"),
            ("Bob +44 (0) 7700.900.123", "Bob"),
            ("Team 42", "Team 42"),
            ("12/34", "12/34"),
            ("030/123456", None),
        ],
    )
    def test_a_phone_number_in_a_name_is_left_out(
        self, raw: str, name: str | None
    ) -> None:
        assert _profile_name(raw) == name
        handle = _handle(_profile_name(raw), BOB)
        assert all(len(run) < 7 for run in re.findall(r"\d+", handle))

    async def test_a_phone_number_in_a_name_never_reaches_the_room(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.deliver(ACCOUNT, b.fake.message(BOB, "a", name="Bob 030/123456"))
        b.fake.deliver(ACCOUNT, b.fake.message(STRANGER, "b", name="Team 42"))
        await until(lambda: len(b.messages) == 2)
        assert [m.sender_name for m in b.messages] == [
            "Bob_bbbbbbbb",
            "Team42_cccccccc",
        ]
        assert "123456" not in b.messages[0].model_dump_json()

    async def test_nobody_is_named_while_the_contacts_cannot_be_read(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        for _ in range(3):
            fake.answer("listContacts", error=(-3, "IO error", None))
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "hi", name="Maybe a nickname"))
        await until(lambda: b.messages)
        assert b.messages[0].sender_name == "signal_aaaaaaaa"

    async def test_a_failing_contacts_read_is_not_asked_again_at_every_message(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """A daemon timing out on listContacts while it still delivers would
        otherwise hold every message up behind another ask, and log a
        warning for each."""
        b = await running()
        await until(lambda: b.adapter._swept and not b.adapter._tasks)
        fake.calls.clear()
        b.adapter._contacts = None
        fake.answer("listContacts", error=(-3, "IO error", None))
        for text in ("one", "two", "three"):
            fake.deliver(ACCOUNT, fake.message(ALICE, text))
        await until(lambda: len(b.messages) == 3)
        assert len(fake.sent("listContacts")) == 1
        assert {m.sender_name for m in b.messages} == {"signal_aaaaaaaa"}

        assert b.adapter._contacts_failed_at is not None
        b.adapter._contacts_failed_at -= b.adapter.contacts_retry_seconds
        fake.deliver(ACCOUNT, fake.message(ALICE, "four"))
        await until(lambda: len(b.messages) == 4)
        assert b.messages[-1].sender_name == "AliceExample_aaaaaaaa"

    async def test_a_contacts_read_that_timed_out_backs_off_from_when_it_failed(
        self,
        running: Open,
        fake: FakeSignalCli,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A daemon that hangs on listContacts fails it only at the RPC
        timeout: the wait before it is asked again starts then, or most of
        it has already gone by."""
        b = await running()
        await until(lambda: b.adapter._swept and not b.adapter._tasks)
        fake.calls.clear()
        b.adapter._contacts = None
        contacts_take(daemon_module._RPC_TIMEOUT, fake, clock, monkeypatch)
        fake.answer("listContacts", error=(-3, "IO error", None))
        fake.deliver(ACCOUNT, fake.message(ALICE, "one"))
        await until(lambda: b.messages)

        clock.ahead += b.adapter.contacts_retry_seconds - 1
        fake.deliver(ACCOUNT, fake.message(ALICE, "two"))
        await until(lambda: len(b.messages) == 2)
        assert len(fake.sent("listContacts")) == 1

        clock.ahead += 1
        fake.deliver(ACCOUNT, fake.message(ALICE, "three"))
        await until(lambda: len(b.messages) == 3)
        assert [m.sender_name for m in b.messages] == [
            "signal_aaaaaaaa",
            "signal_aaaaaaaa",
            "AliceExample_aaaaaaaa",
        ]

    async def test_a_failing_profile_read_is_not_asked_again_at_every_message(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "contacts read"))
        await until(lambda: b.messages)
        fake.calls.clear()
        fake.answer("listContacts", error=(-3, "IO error", None))
        fake.deliver(ACCOUNT, fake.message(BOB, "one", name="Bob"))
        fake.deliver(ACCOUNT, fake.message(STRANGER, "two", name="Dana"))
        await until(lambda: len(b.messages) == 3)
        assert len(fake.sent("listContacts")) == 1
        assert [m.sender_name for m in b.messages[1:]] == [
            "signal_bbbbbbbb",
            "signal_cccccccc",
        ]

    async def test_a_profile_read_that_timed_out_backs_off_from_when_it_failed(
        self,
        running: Open,
        fake: FakeSignalCli,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "contacts read"))
        await until(lambda: b.messages)
        fake.calls.clear()
        contacts_take(daemon_module._RPC_TIMEOUT, fake, clock, monkeypatch)
        fake.answer("listContacts", error=(-3, "IO error", None))
        fake.deliver(ACCOUNT, fake.message(BOB, "one", name="Bob"))
        await until(lambda: len(b.messages) == 2)

        clock.ahead += b.adapter.contacts_retry_seconds - 1
        fake.deliver(ACCOUNT, fake.message(STRANGER, "two", name="Dana"))
        await until(lambda: len(b.messages) == 3)
        assert len(fake.sent("listContacts")) == 1

        clock.ahead += 1
        fake.deliver(ACCOUNT, fake.message(BOB, "three", name="Bob"))
        await until(lambda: len(b.messages) == 4)
        assert [m.sender_name for m in b.messages[1:]] == [
            "signal_bbbbbbbb",
            "signal_cccccccc",
            "Bob_bbbbbbbb",
        ]

    async def test_a_delete_for_everyone_is_carried_however_late_it_arrives(
        self, running: Open
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE, BOB])
        late = int((datetime.now(UTC) - timedelta(days=8)).timestamp() * 1000)
        f.deliver(
            ACCOUNT,
            f.message(ALICE, None, timestamp=late, remoteDelete={"timestamp": 12}),
        )
        f.deliver(
            ACCOUNT,
            f.message(
                ALICE,
                None,
                group_id=GROUP,
                timestamp=late + 1,
                adminDelete={"targetAuthorUuid": BOB, "targetSentTimestamp": 13},
            ),
        )
        await until(lambda: len(b.deleted) == 2)
        assert [(d.channel_id, d.message_ref) for d in b.deleted] == [
            (ALICE, f"12:{ALICE}"),
            (GROUP_CHANNEL, f"13:{BOB}"),
        ]
        await asyncio.sleep(0.05)
        assert b.texts() == []

    async def test_a_takeback_or_a_message_too_old_to_relay_asks_for_no_profile(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """Neither needs a name, and a replay after a long stop can carry
        many from people outside the contacts: each profile asked for holds
        up the live messages behind it."""
        b = await running(bridged=(GROUP_CHANNEL,))
        fake.group(ACCOUNT, GROUP, members=[ALICE, BOB, STRANGER])
        late = int((datetime.now(UTC) - timedelta(days=8)).timestamp() * 1000)
        fake.deliver(
            ACCOUNT, fake.message(STRANGER, "old", group_id=GROUP, timestamp=late)
        )
        fake.deliver(ACCOUNT, fake.message(BOB, None, remoteDelete={"timestamp": 12}))
        fake.deliver(ACCOUNT, fake.message(ALICE, "now", group_id=GROUP))
        await until(lambda: b.messages and b.deleted)
        asked = [p["recipient"] for p in fake.sent("listContacts") if "recipient" in p]
        assert asked == [[ALICE]]
        assert [m.sender_name for m in b.messages] == ["AliceExample_aaaaaaaa"]

    async def test_events_under_the_accounts_new_number_are_taken(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The phone moved to a new number: signal-cli names the account's
        events by it, on the stream opened by the account's ACI."""
        b = await running()
        fake.accounts[ACCOUNT].number = "+15550100077"
        fake.deliver(ACCOUNT, fake.message(ALICE, "after the move"))
        fake.deliver(ACCOUNT, fake.message(ALICE, "and again"))
        await until(lambda: len(b.messages) == 2)
        assert await b.adapter.home_deeplink() == "https://signal.me/#p/+15550100077"
        assert len(fake.sent("listAccounts")) == 2

    async def test_a_new_number_is_still_followed_after_a_restart(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """An own connection entered by its number starts after the phone
        moved to a new one: the account its phone confirmed is found by its
        ACI, under the new number."""
        fake.accounts[ACCOUNT].number = "+15550100077"
        b = await running()
        assert b.adapter._session is not None
        assert await b.adapter.attention() is None
        assert await b.adapter.home_deeplink() == "https://signal.me/#p/+15550100077"
        fake.deliver(ACCOUNT, fake.message(ALICE, "after the restart"))
        await until(lambda: b.messages)

    async def test_an_unconfirmed_account_is_not_followed_to_a_new_number(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        fake.accounts[ACCOUNT].number = "+15550100077"
        state = confirmed_state()
        state["confirmation"] = {**state["confirmation"], "confirmed_at": None}  # type: ignore[dict-item]
        b = await running(state=state)
        assert b.adapter._session is None
        assert "Link the phone to the daemon again" in (
            await b.adapter.attention() or ""
        )

    async def test_a_command(self, running: Open) -> None:
        b = await running()
        b.fake.deliver(ACCOUNT, b.fake.message(STRANGER, "!link-account 4321"))
        await until(lambda: b.commands)
        command = b.commands[0]
        assert (command.command, command.args) == ("link-account", "4321")
        assert (command.channel_id, command.channel_type) == (STRANGER, "lobby")

    async def test_mentions_and_quotes(self, running: Open) -> None:
        b = await running()
        b.fake.deliver(
            ACCOUNT,
            b.fake.message(
                ALICE,
                f"{MENTION_MARK} please",
                mentions=[{"name": "", "uuid": ACCOUNT, "start": 0, "length": 1}],
                quote={"id": 77, "authorUuid": ACCOUNT, "text": "earlier"},
            ),
        )
        await until(lambda: b.messages)
        message = b.messages[0]
        assert message.content == "@Switch please"
        assert message.self_mention_token == ACCOUNT
        assert message.root_id == f"77:{ACCOUNT}"
        assert message.replies_to_app

    async def test_what_the_phone_itself_sends_is_ignored(self, running: Open) -> None:
        b = await running()
        b.fake.deliver(ACCOUNT, b.fake.note_to_self(ACCOUNT, "my shopping list"))
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "after"))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["after"]

    async def test_an_event_for_another_account_is_dropped_loudly(
        self, running: Open, caplog: pytest.LogCaptureFixture
    ) -> None:
        b = await running()
        with caplog.at_level(logging.ERROR):
            b.fake.deliver_raw(
                ACCOUNT,
                {
                    "account": "+15550100099",
                    "envelope": b.fake.message(ALICE, "not ours"),
                },
            )
            b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "ours"))
            await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["ours"]
        assert "another account" in caplog.text

    async def test_the_stream_is_closed_while_the_bridge_is_not_surely_held(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """signal-cli takes messages off Signal's servers only while a
        stream is open, so a stream left open while this process can't act
        on what it reads would lose them. It is closed as soon as that is
        noticed, and opened again from the last event handled once the
        bridge is surely held."""
        b = await running()
        fake.deliver(ACCOUNT, fake.message(ALICE, "first"))
        await until(lambda: b.messages)
        position = b.adapter._last_event_id

        b.holds = False
        fake.deliver(ACCOUNT, fake.message(ALICE, "held back"))
        await until(lambda: not fake.connected(ACCOUNT))
        opened = len(fake.stream_requests)
        fake.deliver(ACCOUNT, fake.message(ALICE, "while closed"))
        await asyncio.sleep(0.1)
        assert len(fake.stream_requests) == opened
        assert [m.content for m in b.messages] == ["first"]

        b.holds = True
        await until(lambda: len(b.messages) == 3)
        assert [m.content for m in b.messages] == [
            "first",
            "held back",
            "while closed",
        ]
        assert fake.stream_requests[opened].headers["last-event-id"] == position

    async def test_messages_a_week_old_are_dropped_and_counted_once(
        self, running: Open
    ) -> None:
        b = await running(bridged=(ALICE,))
        old = int((datetime.now(UTC) - timedelta(days=8)).timestamp() * 1000)
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "one", timestamp=old))
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "two", timestamp=old + 1))
        await until(lambda: b.texts())
        await asyncio.sleep(0.05)
        assert b.messages == []
        (notice,) = b.texts()
        assert "2 messages sent here more than 7 days ago" in notice

    async def test_edits_deletes_and_reactions_are_reported(
        self, running: Open
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE, BOB])
        edit = f.message(ALICE, None)
        edit["dataMessage"] = None
        edit["editMessage"] = {
            "targetSentTimestamp": 10,
            "dataMessage": {"timestamp": 11, "message": "fixed"},
        }
        f.deliver(ACCOUNT, edit)
        f.deliver(ACCOUNT, f.message(ALICE, None, remoteDelete={"timestamp": 12}))
        f.deliver(
            ACCOUNT,
            f.message(
                ALICE,
                None,
                group_id=GROUP,
                adminDelete={"targetAuthorUuid": BOB, "targetSentTimestamp": 13},
            ),
        )
        f.deliver(
            ACCOUNT,
            f.message(
                ALICE,
                None,
                reaction={
                    "emoji": "👍",
                    "targetAuthorUuid": ACCOUNT,
                    "targetSentTimestamp": 14,
                    "isRemove": False,
                },
            ),
        )
        await until(lambda: b.reactions)
        assert [(e.channel_id, e.message_ref, e.content) for e in b.edited] == [
            (ALICE, f"10:{ALICE}", "fixed")
        ]
        assert [(d.channel_id, d.message_ref) for d in b.deleted] == [
            (ALICE, f"12:{ALICE}"),
            (GROUP_CHANNEL, f"13:{BOB}"),
        ]
        reaction = b.reactions[0]
        assert (reaction.message_ref, reaction.reaction, reaction.added) == (
            f"14:{ACCOUNT}",
            "👍",
            True,
        )
        assert b.messages == []

    async def test_what_is_not_relayed_and_what_says_so(self, running: Open) -> None:
        b = await running()
        f = b.fake
        f.deliver(ACCOUNT, f.message(ALICE, "secret photo", viewOnce=True))
        for _ in range(2):
            call = f.message(ALICE, None)
            call["dataMessage"] = None
            call["callMessage"] = {"offerMessage": {"id": 1}}
            f.deliver(ACCOUNT, call)
        f.deliver(
            ACCOUNT, f.message(ALICE, None, pinMessage={"targetSentTimestamp": 1})
        )
        story = f.message(ALICE, None)
        story["dataMessage"] = None
        story["storyMessage"] = {"textAttachment": {"text": "x"}}
        f.deliver(ACCOUNT, story)
        f.deliver(
            ACCOUNT, f.message(ALICE, None, sticker={"packId": "p", "stickerId": 1})
        )
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["(sticker)"]
        texts = b.texts()
        assert sum("view-once" in t for t in texts) == 1
        assert sum("can't take calls" in t for t in texts) == 1
        assert len(texts) == 2

    async def test_a_quiet_reply_signal_cli_refused_logs_no_number(
        self, running: Open, caplog: pytest.LogCaptureFixture
    ) -> None:
        """signal-cli names a recipient by number in some errors: the
        warning that a reply didn't go out says what it said without it."""
        b = await running()
        b.fake.answer(
            "send",
            error=(
                -32603,
                f"Failed to send message: Untrusted identity: {ALICE_NUMBER}",
                None,
            ),
        )
        with caplog.at_level(logging.DEBUG):
            b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "one", expiresInSeconds=3600))
            await until(lambda: "Could not reply in Signal chat" in caplog.text)
        assert "Untrusted identity: [number]" in caplog.text
        assert ALICE_NUMBER.lstrip("+") not in caplog.text

    async def test_a_disappearing_chat_is_told_once(self, running: Open) -> None:
        b = await running()
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "one", expiresInSeconds=3600))
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "two", expiresInSeconds=3600))
        await until(lambda: len(b.messages) == 2)
        assert sum("disappearing messages" in t for t in b.texts()) == 1
        assert b.adapter.adapter_state["disappearing_told"] == [told_mark(ALICE)]
        assert ALICE not in str(b.saved)

    async def test_chat_ids_an_earlier_build_kept_are_dropped(
        self, running: Open
    ) -> None:
        b = await running(
            state={**confirmed_state(), "disappearing_told": [ALICE, GROUP_CHANNEL]}
        )
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "one", expiresInSeconds=3600))
        await until(
            lambda: (
                b.adapter.adapter_state["disappearing_told"] != [ALICE, GROUP_CHANNEL]
            )
        )
        assert sum("disappearing messages" in t for t in b.texts()) == 1
        assert b.adapter.adapter_state["disappearing_told"] == [told_mark(ALICE)]
        assert ALICE not in str(b.saved)

    async def test_strangers_and_contacts_are_told_nothing_switch_cant_carry(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """Every message to a new contact counts against the account with
        Signal, so only the core's capped lobby notice ever answers someone
        who isn't linked, the phone's own contacts included."""
        fake.accounts[ACCOUNT].contacts = [
            {"number": None, "uuid": BOB, "givenName": "Bob"}
        ]
        b = await running()
        for person in (STRANGER, BOB):
            for _ in range(2):
                fake.deliver(ACCOUNT, fake.message(person, "x", viewOnce=True))
                call = fake.message(person, None)
                call["dataMessage"] = None
                call["callMessage"] = {"offerMessage": {"id": 1}}
                fake.deliver(ACCOUNT, call)
                fake.deliver(ACCOUNT, fake.message(person, "hi", expiresInSeconds=3600))
        fake.deliver(ACCOUNT, fake.message(ALICE, "last"))
        await until(lambda: any(m.content == "last" for m in b.messages))
        assert fake.sent("send") == []
        assert "disappearing_told" not in b.adapter.adapter_state

    async def test_a_linked_member_is_told_once_a_day(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        for _ in range(3):
            fake.deliver(ACCOUNT, fake.message(ALICE, "x", viewOnce=True))
        fake.deliver(ACCOUNT, fake.message(ALICE, "last"))
        await until(lambda: b.messages)
        assert sum("view-once" in t for t in b.texts()) == 1

        for key in b.adapter._told_at:
            b.adapter._told_at[key] -= 86_400.0
        fake.deliver(ACCOUNT, fake.message(ALICE, "x", viewOnce=True))
        await until(lambda: sum("view-once" in t for t in b.texts()) == 2)

    async def test_in_a_group_only_the_room_and_linked_members_are_told(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        fake.group(ACCOUNT, GROUP, members=[ALICE, BOB])
        for person in (BOB, ALICE, ALICE):
            fake.deliver(
                ACCOUNT, fake.message(person, "x", group_id=GROUP, viewOnce=True)
            )
        fake.deliver(
            ACCOUNT,
            fake.message(BOB, "hi", group_id=GROUP, expiresInSeconds=3600),
        )
        fake.deliver(ACCOUNT, fake.message(BOB, "last", group_id=GROUP))
        await until(lambda: any(m.content == "last" for m in b.messages))
        sends = fake.sent("send")
        assert [s.get("recipient") for s in sends if "view-once" in s["message"]] == [
            [ALICE]
        ]
        assert [s.get("groupId") for s in sends if "disappearing" in s["message"]] == [
            GROUP
        ]
        assert len(sends) == 2

    async def test_files_are_fetched_later_and_only_by_a_strict_id(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.accounts[ACCOUNT].attachments["Ab12Cd34Ef56.png"] = b"\x89PNG"
        b.fake.deliver(
            ACCOUNT,
            b.fake.message(
                ALICE,
                "files",
                attachments=[
                    {"contentType": "text/x-signal-plain", "id": "LongText0001.txt"},
                    {
                        "contentType": "image/png",
                        "id": "Ab12Cd34Ef56.png",
                        "filename": "../../etc/a.png",
                        "size": 4,
                    },
                    {
                        "contentType": "image/png",
                        "id": "../../../etc/passwd",
                        "size": 4,
                    },
                ],
            ),
        )
        await until(lambda: b.messages)
        message = b.messages[0]
        assert [(p.filename, p.source) for p in message.pending_files] == [
            ("a.png", "Ab12Cd34Ef56.png")
        ]
        assert len(message.attachment_failures) == 1
        fetched = await b.adapter.download_inbound_file(message.pending_files[0])
        assert fetched.data == b"\x89PNG"
        with pytest.raises(ValueError, match="not a signal-cli attachment id"):
            await b.adapter.download_inbound_file(
                PendingFile(filename="x", mimetype="image/png", size=1, source="../x")
            )
        assert b.fake.sent("getAttachment") == [
            {"id": "Ab12Cd34Ef56.png", "account": ACCOUNT}
        ]


class TestConfirmation:
    async def test_nothing_is_relayed_until_the_phone_sends_the_code(
        self, running: Open
    ) -> None:
        b = await running(state={})
        confirmation = b.saved[-1]["confirmation"]
        assert isinstance(confirmation, dict)
        code = confirmation["code"]
        assert len(code) == 6 and code.isdigit()
        assert confirmation["account"] == ACCOUNT
        assert confirmation["confirmed_at"] is None
        assert await b.adapter.attention() == (
            f"Confirm this Signal account from its phone: send {code} to Note to "
            "Self in Signal."
        )
        wrong = "111111" if code == "000000" else "000000"
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "while unconfirmed"))
        b.fake.deliver(ACCOUNT, b.fake.note_to_self(ACCOUNT, wrong))
        b.fake.deliver(ACCOUNT, b.fake.note_to_self(ACCOUNT, f" {code} "))
        await until(lambda: b.adapter._confirmed)
        assert b.messages == [] and b.adapter._handles == {}
        assert await b.adapter.attention() is None
        stored = b.adapter.adapter_state["confirmation"]
        assert isinstance(stored, dict) and stored["confirmed_at"]
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "now relayed"))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["now relayed"]
        assert b.texts() == []

    async def test_an_own_account_with_no_phone_needs_no_code(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """Registered on signal-cli itself: no other device can send the code,
        since signal-cli is never handed its own sends, and no personal phone
        is in it."""
        fake.accounts[ACCOUNT].devices = [1]
        b = await running(state={})
        assert b.adapter._confirmed
        stored = b.adapter.adapter_state["confirmation"]
        assert isinstance(stored, dict) and stored["confirmed_at"]
        assert await b.adapter.attention() is None
        fake.deliver(ACCOUNT, fake.message(ALICE, "relayed"))
        await until(lambda: b.messages)

    async def test_an_own_account_already_waiting_with_no_phone_is_let_go(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        fake.accounts[ACCOUNT].devices = [1]
        state = confirmed_state()
        state["confirmation"] = {**state["confirmation"], "confirmed_at": None}  # type: ignore[dict-item]
        b = await running(state=state)
        assert b.adapter._confirmed
        assert await b.adapter.attention() is None

    async def test_an_account_with_a_phone_or_on_the_official_app_needs_the_code(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        own = await running(state={})
        assert not own.adapter._confirmed
        await own.adapter.stop()
        fake.accounts[ACCOUNT].devices = [1]
        shared = await running(config=shared_config(), state={})
        assert not shared.adapter._confirmed
        assert "Note to Self" in (await shared.adapter.attention() or "")

    async def test_a_confirmation_of_another_account_does_not_count(
        self, running: Open
    ) -> None:
        state = confirmed_state()
        state["confirmation"] = {**state["confirmation"], "account": BOB}  # type: ignore[dict-item]
        b = await running(state=state)
        assert not b.adapter._confirmed
        assert "Confirm this Signal account" in (await b.adapter.attention() or "")

    async def test_a_shared_account_unconfirmed_after_a_day_says_so(
        self, running: Open
    ) -> None:
        issued = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
        state: dict[str, object] = {
            "confirmation": {
                "code": "654321",
                "account": ACCOUNT,
                "issued_at": issued,
                "confirmed_at": None,
            }
        }
        b = await running(config=shared_config(), state=state)
        attention = await b.adapter.attention() or ""
        assert "Note to Self" not in attention, "the code no longer helps"
        assert attention == (
            "This Signal account wasn't confirmed from its phone within a day, "
            "so Switch has deleted its copy of the account, or soon will. "
            "Disconnect Signal and connect it again to start over."
        )

    async def test_nothing_is_sent_from_an_account_its_phone_hasnt_confirmed(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """An edit can move a connection with rooms to another account on the
        daemon, maybe someone's personal Signal: until its phone sends the
        code, no agent writes from it, and a group it isn't in is not taken
        for gone, which would unlink the room for good."""
        fake.group(ACCOUNT, GROUP, members=[ALICE], member=False)
        b = await running(state={}, bridged=(GROUP_CHANNEL,))
        quiet = await running(listening=False, state=dict(b.adapter.adapter_state))
        for adapter in (b.adapter, quiet.adapter):
            for channel in (ALICE, GROUP_CHANNEL):
                with pytest.raises(SignalRefused) as refused:
                    await adapter.send_message(channel, "helper", "hi")
                assert SignalAdapter.classify_refusal(refused.value) == "bounded"
                assert not SignalAdapter.refused_as_gone(refused.value)
                assert not refused.value.channel_reachable
                assert refused.value.reason == (
                    "this Signal account is waiting to be confirmed from its "
                    "phone, and Switch sends nothing from it until then."
                )
            await adapter.notify_working(ALICE, "helper", None)
        assert fake.sent() == [] and fake.sent("sendTyping") == []

        confirmation = b.adapter.adapter_state["confirmation"]
        assert isinstance(confirmation, dict)
        fake.deliver(ACCOUNT, fake.note_to_self(ACCOUNT, str(confirmation["code"])))
        await until(lambda: b.adapter._confirmed)
        await b.adapter.send_message(ALICE, "helper", "hi")
        assert [p["recipient"] for p in fake.sent()] == [[ALICE]]

    async def test_nothing_is_sent_after_an_edit_before_the_new_accounts_code_is_saved(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An edit restarts the connection on another account, and the row
        still holds the old account's confirmation until the new account's
        first code is saved. Confirmed for the old account is not confirmed
        for this one, so nothing goes out meanwhile."""
        saving = asyncio.Event()
        saved = asyncio.Event()
        save_state = FastSignalAdapter._save_state

        async def slow_save(self: FastSignalAdapter, **changes: object) -> None:
            if "confirmation" in changes and not saved.is_set():
                saving.set()
                await saved.wait()
            await save_state(self, **changes)

        monkeypatch.setattr(FastSignalAdapter, "_save_state", slow_save)
        state = confirmed_state()
        state["confirmation"] = {**state["confirmation"], "account": OTHER_ACCOUNT}  # type: ignore[dict-item]
        b = await running(listening=False, state=state)
        b.adapter.set_listening(True)
        b.adapter._listener = asyncio.create_task(b.adapter._listen())
        b.adapter._listener.add_done_callback(b.adapter._listener_ended)
        await asyncio.wait_for(saving.wait(), 2)
        try:
            with pytest.raises(SignalRefused) as refused:
                await b.adapter.send_message(ALICE, "helper", "hi")
            assert SignalAdapter.classify_refusal(refused.value) == "bounded"
            assert not SignalAdapter.refused_as_gone(refused.value)
        finally:
            saved.set()
        await until(lambda: fake.connected(ACCOUNT))
        assert fake.sent() == []

    @pytest.mark.parametrize("official", [False, True], ids=["own", "official"])
    @pytest.mark.parametrize("stored", ["no confirmation", "the old account's"])
    async def test_a_quiet_copy_sends_nothing_without_this_accounts_confirmation(
        self, running: Open, fake: FakeSignalCli, official: bool, stored: str
    ) -> None:
        """A quiet copy reads the row once, at start. One that read it before
        the listening copy saved a code holds no confirmation at all, or,
        after an edit, the old account's. Neither lets it send, a link
        prompt or a reply, until it is handed this account's confirmation."""
        state: dict[str, object] = {}
        if stored == "the old account's":
            state = confirmed_state()
            state["confirmation"] = {
                **state["confirmation"],  # type: ignore[dict-item]
                "account": OTHER_ACCOUNT,
            }
        fake.group(ACCOUNT, GROUP, members=[ALICE])
        quiet = await running(
            config=shared_config() if official else None,
            listening=False,
            state=state,
        )
        assert quiet.adapter._aci == ACCOUNT
        for channel in (ALICE, GROUP_CHANNEL):
            with pytest.raises(SignalRefused) as refused:
                await quiet.adapter.send_message(channel, "helper", "hi")
            assert SignalAdapter.classify_refusal(refused.value) == "bounded"
            assert not SignalAdapter.refused_as_gone(refused.value)
        assert fake.sent() == []

        quiet.adapter.observe_adapter_state(confirmed_state())
        await quiet.adapter.send_message(ALICE, "helper", "hi")
        assert [p["recipient"] for p in fake.sent()] == [[ALICE]]

    async def test_a_connection_from_an_earlier_release_stays_paused(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running(
            config={
                "daemon_url": DAEMON_URL,
                "account": NUMBER,
                "allowed_senders": [ALICE_NUMBER],
            }
        )
        attention = await b.adapter.attention() or ""
        assert "Disconnect it and connect Signal again" in attention
        # What deleting it does (`delete_bridge`): its rooms are detached
        # as an install's are, and purged after the grace period.
        assert "Its rooms stay in Switch, no longer linked to Signal" in attention
        grace = CollaborationBridgeLifecycleService.UNINSTALL_PURGE_GRACE_DAYS
        assert f"deleted {grace} days later" in attention
        assert fake.stream_requests == [] and fake.calls == []
        with pytest.raises(SignalRefused) as refused:
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert SignalAdapter.classify_refusal(refused.value) == "bounded"


class TestStream:
    async def test_the_position_is_saved_and_resumed_from(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        for text in ("one", "two", "three"):
            fake.deliver(ACCOUNT, fake.message(ALICE, text))
        await until(lambda: len(b.messages) == 3)
        await until(
            lambda: (
                b.adapter.adapter_state.get("last_event_id") == b.adapter._last_event_id
            )
        )
        position = b.adapter.adapter_state["last_event_id"]
        assert isinstance(position, str)
        assert len(fake.stream_requests) == 1
        assert "last-event-id" not in fake.stream_requests[0].headers

        await fake.drop_streams()
        await until(lambda: len(fake.stream_requests) == 2)
        resumed = fake.stream_requests[-1]
        assert resumed.headers["last-event-id"] == position
        assert resumed.url.params["account"] == ACCOUNT
        await until(lambda: fake.connected(ACCOUNT))
        assert len(b.messages) == 3

        await b.adapter.stop()
        again = await connect(fake, state=dict(b.adapter.adapter_state))
        try:
            assert fake.stream_requests[-1].headers["last-event-id"] == position
        finally:
            await again.adapter.stop()

    async def test_what_arrives_while_disconnected_is_not_lost(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        await fake.drop_streams()
        fake.deliver(ACCOUNT, fake.message(ALICE, "while away"))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["while away"]

    async def test_the_position_is_saved_only_while_held(self, running: Open) -> None:
        b = await running()
        b.holds = False
        before = len(b.saved)
        b.adapter._note_position("later-99")
        await asyncio.sleep(0.05)
        await b.adapter.stop()
        assert len(b.saved) == before

    async def test_a_position_save_under_way_cannot_undo_the_confirmation(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running(state={})
        confirmation = b.adapter.adapter_state["confirmation"]
        assert isinstance(confirmation, dict)
        store = SlowStore()
        b.adapter.set_adapter_state_persister(store)
        fake.deliver(ACCOUNT, fake.message(ALICE, "while unconfirmed"))
        await asyncio.wait_for(store.entered.wait(), 2.0)
        fake.deliver(ACCOUNT, fake.note_to_self(ACCOUNT, confirmation["code"]))
        await asyncio.sleep(0.05)

        store.opened.set()
        await until(lambda: b.adapter._confirmed)
        await until(
            lambda: (
                store.landed
                and store.landed[-1].get("last_event_id") == b.adapter._last_event_id
            )
        )

        assert store.most_in_flight == 1
        confirmed = [
            bool(state["confirmation"]["confirmed_at"])  # type: ignore[index]
            for state in store.landed
        ]
        assert confirmed[-1] and confirmed == sorted(confirmed)
        assert dict(b.adapter.adapter_state) == store.landed[-1]

    async def test_a_position_noted_during_a_save_is_saved_after_it(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        store = SlowStore()
        b.adapter.set_adapter_state_persister(store)
        fake.deliver(ACCOUNT, fake.message(ALICE, "one"))
        await asyncio.wait_for(store.entered.wait(), 2.0)
        fake.deliver(ACCOUNT, fake.message(ALICE, "two"))
        await until(lambda: len(b.messages) == 2)
        last = b.adapter._last_event_id

        store.opened.set()

        await until(
            lambda: store.landed and store.landed[-1].get("last_event_id") == last
        )

    async def test_a_state_the_persister_refused_is_not_kept(
        self, running: Open
    ) -> None:
        b = await running()
        before = dict(b.adapter.adapter_state)

        async def refuse(state: dict[str, object]) -> None:
            raise RuntimeError("this process no longer holds the bridge")

        b.adapter.set_adapter_state_persister(refuse)
        with pytest.raises(RuntimeError, match="no longer holds"):
            await b.adapter.update_adapter_state({"disappearing_told": [ALICE]})
        assert dict(b.adapter.adapter_state) == before

    async def test_a_stream_gone_silent_is_opened_again_from_its_position(
        self, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A connection that died without closing sends nothing, not even
        signal-cli's keepalives: the stream is taken for dead, and what
        signal-cli wrote to it meanwhile is read again from after the last
        event handled."""
        monkeypatch.setattr(daemon_module, "STREAM_READ_TIMEOUT", 0.3)
        async with served_over_http(fake) as url:
            daemon = SignalDaemon(
                http=httpx.AsyncClient(),
                streams=httpx.AsyncClient(),
                url=url,
                secret=fake.secret,
            )
            b = await connect(fake, config=shared_config(), daemon=daemon)
            try:
                fake.deliver(ACCOUNT, fake.message(ALICE, "before"))
                await until(lambda: b.messages)
                position = b.adapter._last_event_id
                opened = len(fake.stream_requests)
                fake.deliver_in_flight(ACCOUNT, fake.message(ALICE, "lost in transit"))

                await until(lambda: len(fake.stream_requests) > opened, timeout=5.0)
                assert fake.stream_requests[opened].headers["last-event-id"] == position
                await until(lambda: len(b.messages) == 2, timeout=5.0)
                assert [m.content for m in b.messages] == ["before", "lost in transit"]
            finally:
                await b.adapter.stop()
                await daemon.aclose()
        assert "aren't reaching Switch" not in (await b.adapter.attention() or "")

    async def test_keepalives_keep_a_quiet_stream_open(
        self, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(daemon_module, "STREAM_READ_TIMEOUT", 0.3)
        fake.keepalive_every = 0.05
        async with served_over_http(fake) as url:
            daemon = SignalDaemon(
                http=httpx.AsyncClient(),
                streams=httpx.AsyncClient(),
                url=url,
                secret=fake.secret,
            )
            b = await connect(fake, config=shared_config(), daemon=daemon)
            try:
                await asyncio.sleep(1.0)
                assert len(fake.stream_requests) == 1
                fake.deliver(ACCOUNT, fake.message(ALICE, "still here"))
                await until(lambda: b.messages)
            finally:
                await b.adapter.stop()
                await daemon.aclose()

    async def test_a_stream_task_that_dies_says_so(
        self,
        running: Open,
        fake: FakeSignalCli,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        b = await running()
        assert b.adapter._session is not None

        def broken(last_event_id: str | None) -> object:
            raise RuntimeError("a fault nobody expected")

        monkeypatch.setattr(b.adapter._session, "events", broken)
        with caplog.at_level(logging.ERROR):
            await fake.drop_streams()
            await until(
                lambda: b.adapter._listener is not None and b.adapter._listener.done()
            )
            await asyncio.sleep(0.01)
        note = await b.adapter.attention()
        assert note is not None
        assert "messages sent to it aren't reaching Switch" in note
        assert "Signal event stream for" in caplog.text
        assert "a fault nobody expected" in caplog.text

    async def test_an_account_lost_while_its_code_is_saved_leaves_the_stream_running(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Looking for the account in the background, as the Messaging apps
        page has it do, can drop the session while the stream is saving the
        account's first code. The stream waits for the account, not dies."""
        saving = asyncio.Event()
        saved = asyncio.Event()
        save_state = FastSignalAdapter._save_state

        async def slow_save(self: FastSignalAdapter, **changes: object) -> None:
            if "confirmation" in changes and not saved.is_set():
                saving.set()
                await saved.wait()
            await save_state(self, **changes)

        monkeypatch.setattr(FastSignalAdapter, "_save_state", slow_save)
        b = await running(listening=False, state={})
        b.adapter.set_listening(True)
        b.adapter._listener = asyncio.create_task(b.adapter._listen())
        b.adapter._listener.add_done_callback(b.adapter._listener_ended)
        await asyncio.wait_for(saving.wait(), 2)

        account = fake.accounts.pop(ACCOUNT)
        assert not await b.adapter._resolve_account()
        fake.accounts[ACCOUNT] = account
        saved.set()

        await until(lambda: fake.connected(ACCOUNT))
        assert not b.adapter._listener.done()
        assert b.adapter._stream_trouble is None

    async def test_no_stream_opens_once_the_hold_lapsed_while_waiting_on_the_install(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """Waiting for the install to hold the account again can outlast
        this process's hold on the bridge: the hold is asked again before
        the stream opens."""
        b = await running(config=shared_config(), holder="nobody")
        await until(lambda: len(b.holder_asked) >= 2)
        b.holds = False
        b.holder = "this_connection"
        await until(lambda: len(b.holder_asked) >= 3)
        await asyncio.sleep(0.05)
        assert fake.stream_requests == []

        b.holds = True
        await until(lambda: fake.connected(ACCOUNT))

    async def test_an_unreachable_daemon_is_retried(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        fake.unreachable = True
        await fake.drop_streams()
        await asyncio.sleep(0.05)
        fake.unreachable = False
        fake.deliver(ACCOUNT, fake.message(ALICE, "back"))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["back"]


class TestDaemonTrouble:
    """An own daemon that is down, refusing, or without the account, as the
    connection starts or while it runs: waited out, and said on the
    connection, by every copy, until it works again."""

    async def test_an_own_daemon_still_starting_is_waited_out(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The proxy in front of a daemon still starting answers 502. A
        bridge that failed to start on that would stay down for good."""
        fake.proxy_status = 502
        b = await running()
        assert b.adapter._session is None
        fake.proxy_status = None
        await until(lambda: fake.connected(ACCOUNT))
        fake.deliver(ACCOUNT, fake.message(ALICE, "after the wait"))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["after the wait"]

    async def test_a_daemon_name_that_does_not_resolve_at_start_is_waited_out(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        list_accounts = SignalDaemon.list_accounts
        failures = [OutboundHostUnresolved("signal-cli.test does not resolve")]

        async def flaky(daemon: SignalDaemon) -> object:
            if failures:
                raise failures.pop()
            return await list_accounts(daemon)

        monkeypatch.setattr(SignalDaemon, "list_accounts", flaky)
        await running()
        await until(lambda: fake.connected(ACCOUNT))

    async def test_a_quiet_copy_started_without_its_account_sends_once_it_is_back(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        account = fake.accounts.pop(ACCOUNT)
        quiet = await running(listening=False)
        assert quiet.adapter._session is None
        fake.accounts[ACCOUNT] = account
        await quiet.adapter.send_message(ALICE, "helper", "hi")
        assert [p["recipient"] for p in fake.sent()] == [[ALICE]]

    async def test_a_quiet_copys_link_again_clears_once_the_daemon_has_it(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        account = fake.accounts.pop(ACCOUNT)
        quiet = await running(listening=False)
        fake.accounts[ACCOUNT] = account
        # Answered at once from what the copy knew; it looks again meanwhile.
        assert "Link the phone to the daemon again" in (
            await quiet.adapter.attention() or ""
        )
        await until(lambda: quiet.adapter._session is not None)
        assert await quiet.adapter.attention() is None
        assert await quiet.adapter.attention_action() is None

    async def test_erasing_a_person_before_the_account_is_found_fails_loudly(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        account = fake.accounts.pop(ACCOUNT)
        quiet = await running(listening=False)
        with pytest.raises(BridgeOperationError):
            await quiet.adapter.forget_person(ALICE)
        assert fake.sent("removeContact") == []
        fake.accounts[ACCOUNT] = account
        await quiet.adapter.forget_person(ALICE)
        assert fake.sent("removeContact") == [
            {"recipient": ALICE, "forget": True, "account": ACCOUNT}
        ]

    async def test_a_refused_secret_is_said_by_every_copy_until_accepted(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The workspace rotated the token on its proxy and not in Switch:
        every stream request answers 401."""
        b = await running()
        quiet = await running(listening=False)
        secret = fake.secret
        fake.secret = "rotated-on-the-proxy"
        await fake.drop_streams()
        await until(
            lambda: b.adapter.adapter_state.get("stream_trouble") == "unauthorized"
        )
        assert "refused Switch's secret" in (await b.adapter.attention() or "")
        row = SimpleNamespace(id="bridge-1", adapter_state=b.saved[-1])
        assert "refused Switch's secret" in (
            await _attention(row, _OneBridge(quiet.adapter)) or ""  # type: ignore[arg-type]
        )

        fake.secret = secret
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") is None)
        await until(lambda: fake.connected(ACCOUNT))
        assert await b.adapter.attention() is None
        row = SimpleNamespace(id="bridge-1", adapter_state=b.saved[-1])
        assert await _attention(row, _OneBridge(quiet.adapter)) is None  # type: ignore[arg-type]

    async def test_a_daemon_that_answers_only_localhost_says_so(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        fake.host_rule = True
        await fake.drop_streams()
        await until(
            lambda: b.adapter.adapter_state.get("stream_trouble") == "host_refused"
        )
        assert "addressed to localhost" in (await b.adapter.attention() or "")

    async def test_a_daemon_that_stays_unreachable_says_so_until_it_answers(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        fake.unreachable = True
        await fake.drop_streams()
        await until(
            lambda: b.adapter.adapter_state.get("stream_trouble") == "unreachable"
        )
        assert b.adapter._stream_failures >= b.adapter.stream_failures_before_attention
        note = await b.adapter.attention() or ""
        assert "can't reach your signal-cli daemon" in note
        assert "buffering" not in note
        fake.unreachable = False
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") is None)
        assert await b.adapter.attention() is None

    async def test_a_stream_that_always_times_out_says_so_though_calls_work(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """A proxy that buffers the event stream: calls are answered, but
        nothing on the stream, keepalives included, ever arrives, and every
        stream times out. Only the stream says whether it works."""
        b = await running()
        asked = len(fake.sent("listAccounts"))
        _streams_time_out(fake, after=0.03)
        await fake.drop_streams()
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") == "silent")
        assert len(fake.stream_requests) > b.adapter.stream_failures_before_attention
        assert len(fake.sent("listAccounts")) == asked
        note = await b.adapter.attention() or ""
        assert "event stream sends nothing" in note
        assert "turn buffering off for /api/v1/events" in note
        assert "can't reach" not in note

    @pytest.mark.parametrize(
        ("trouble", "said"),
        [("unreachable", "can't reach"), ("silent", "event stream sends nothing")],
    )
    async def test_a_new_holder_says_the_stored_trouble_until_its_stream_works(
        self,
        running: Open,
        fake: FakeSignalCli,
        monkeypatch: pytest.MonkeyPatch,
        trouble: str,
        said: str,
    ) -> None:
        """Seeing either took minutes of failed streams: a holder that takes
        over keeps saying it until its own stream shows it works."""
        monkeypatch.setattr(FastSignalAdapter, "stream_settles_seconds", 60.0)
        b = await running(state={**confirmed_state(), "stream_trouble": trouble})
        assert said in (await b.adapter.attention() or "")
        fake.deliver(ACCOUNT, fake.message(ALICE, "it works"))
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") is None)
        assert await b.adapter.attention() is None

    async def test_a_stream_never_answered_is_a_daemon_switch_cant_reach(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """A stream whose answer never comes times out too, but nothing was
        answered for a proxy to buffer: that daemon is one Switch can't
        reach, as one that refuses the connection is."""
        b = await running()
        handle = fake.transport.handler

        async def never_answered(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/events":
                fake.stream_requests.append(request)
                await asyncio.sleep(0.03)
                raise httpx.ReadTimeout("no answer", request=request)
            return await handle(request)  # type: ignore[no-any-return,misc]

        fake.transport.handler = never_answered  # type: ignore[assignment]
        await fake.drop_streams()
        await until(
            lambda: b.adapter.adapter_state.get("stream_trouble") == "unreachable"
        )
        note = await b.adapter.attention() or ""
        assert "can't reach your signal-cli daemon" in note
        assert "buffering" not in note

    @pytest.mark.parametrize("trouble", ["unauthorized", "unreachable", "silent"])
    async def test_a_daemon_answering_without_the_account_says_only_link_again(
        self, running: Open, fake: FakeSignalCli, trouble: str
    ) -> None:
        """The stream's earlier trouble is over once the daemon answers, and
        what it says is that the account is gone: one note, to link again,
        and not one to fix a secret or an address that now work."""
        b = await running()
        quiet = await running(listening=False)
        secret = fake.secret
        handle = fake.transport.handler
        if trouble == "unauthorized":
            fake.secret = "rotated-on-the-proxy"
        elif trouble == "silent":
            _streams_time_out(fake, after=0.03)
        else:
            fake.unreachable = True
        await fake.drop_streams()
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") == trouble)

        fake.secret = secret
        fake.unreachable = False
        fake.transport.handler = handle
        fake.unlink_device(ACCOUNT)
        await until(lambda: "link_again" in b.adapter._attentions)
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") is None)
        assert b.adapter._stream_failures == 0
        note = await b.adapter.attention() or ""
        assert "Link the phone to the daemon again" in note
        assert "secret" not in note and "can't reach" not in note
        assert "buffering" not in note
        row = SimpleNamespace(id="bridge-1", adapter_state=b.saved[-1])
        quiet_note = (
            await _attention(row, _OneBridge(quiet.adapter)) or ""  # type: ignore[arg-type]
        )
        assert "secret" not in quiet_note and "can't reach" not in quiet_note
        assert "buffering" not in quiet_note

    async def test_the_daemon_answering_again_is_logged_by_aci_not_number(
        self, running: Open, fake: FakeSignalCli, caplog: pytest.LogCaptureFixture
    ) -> None:
        b = await running()
        secret = fake.secret
        fake.secret = "rotated-on-the-proxy"
        await fake.drop_streams()
        await until(
            lambda: b.adapter.adapter_state.get("stream_trouble") == "unauthorized"
        )
        fake.secret = secret
        with caplog.at_level(logging.DEBUG):
            assert await b.adapter._resolve_account()
        assert f"Own signal-cli daemon answered for account {ACCOUNT}" in caplog.text
        assert NUMBER not in caplog.text

    async def test_an_account_not_found_yet_is_never_logged_by_its_number(
        self, running: Open, fake: FakeSignalCli, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An own connection entered by its number has no ACI until its
        daemon answers: the log names it by its bridge."""
        fake.unreachable = True
        with caplog.at_level(logging.DEBUG):
            b = await running()
            await until(
                lambda: b.adapter.adapter_state.get("stream_trouble") == "unreachable"
            )
        assert b.adapter._aci is None
        assert f"Could not find Signal account [number] of bridge {BRIDGE}" in (
            caplog.text
        )
        assert f"event stream for [number] of bridge {BRIDGE} can't be opened" in (
            caplog.text
        )
        assert NUMBER not in caplog.text

    async def test_a_stopped_stream_stays_said_when_the_daemon_lacks_the_account(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        b = await running()

        async def broken(events: object) -> None:
            raise RuntimeError("a fault nobody expected")

        monkeypatch.setattr(b.adapter, "_read_stream", broken)
        await fake.drop_streams()
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") == "stopped")
        fake.unlink_device(ACCOUNT)
        assert not await b.adapter._resolve_account()
        assert b.adapter.adapter_state.get("stream_trouble") == "stopped"
        assert "Restart this connection" in (await b.adapter.attention() or "")

    async def test_the_servers_daemon_refusing_is_not_the_workspaces(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running(config=shared_config())
        fake.secret = "rotated-by-the-operator"
        await fake.drop_streams()
        await until(lambda: b.adapter._stream_trouble == "unauthorized")
        assert await b.adapter.attention() is None

    async def test_a_dead_stream_is_said_by_quiet_copies_until_it_runs_again(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        b = await running()
        quiet = await running(listening=False)

        async def broken(events: object) -> None:
            raise RuntimeError("a fault nobody expected")

        monkeypatch.setattr(b.adapter, "_read_stream", broken)
        await fake.drop_streams()
        await until(lambda: b.adapter.adapter_state.get("stream_trouble") == "stopped")
        row = SimpleNamespace(id="bridge-1", adapter_state=b.saved[-1])
        assert "Restart this connection" in (
            await _attention(row, _OneBridge(quiet.adapter)) or ""  # type: ignore[arg-type]
        )

        await b.adapter.stop()
        again = await running(state=dict(b.adapter.adapter_state))
        await until(lambda: again.adapter.adapter_state.get("stream_trouble") is None)
        row = SimpleNamespace(id="bridge-1", adapter_state=again.saved[-1])
        assert await _attention(row, _OneBridge(quiet.adapter)) is None  # type: ignore[arg-type]

    async def test_an_account_unlinked_while_its_stream_is_open_asks_to_link_again(
        self, running: Open, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """signal-cli closes the account and keeps its stream going on
        keepalives: only its account list says the account is gone."""
        monkeypatch.setattr(FastSignalAdapter, "account_check_seconds", 0.02)
        fake.keepalive_every = 0.01
        b = await running()
        await until(lambda: b.adapter._stream_opened)
        account = fake.unlink_device(ACCOUNT)
        await until(lambda: not fake.connected(ACCOUNT))
        assert "link_again" in b.adapter._attentions
        assert await b.adapter.attention_action() == "link_again_own_daemon"
        assert "Link the phone to the daemon again" in (
            await b.adapter.attention() or ""
        )

        fake.accounts[ACCOUNT] = account
        await until(lambda: fake.connected(ACCOUNT))
        fake.deliver(ACCOUNT, fake.message(ALICE, "linked again"))
        await until(lambda: b.messages)
        assert await b.adapter.attention() is None

    async def test_a_number_found_under_another_account_is_confirmed_again(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The connection names its account by number, and the daemon now has
        that number under another account: confirmed for the old one is not
        confirmed for it."""
        b = await running()
        fake.unlink_device(ACCOUNT)
        fake.add_account(OTHER_ACCOUNT, NUMBER)
        await fake.drop_streams()
        await until(lambda: fake.connected(OTHER_ACCOUNT))
        assert b.adapter._aci == OTHER_ACCOUNT
        fake.deliver(OTHER_ACCOUNT, fake.message(ALICE, "to the other account"))
        await asyncio.sleep(0.05)
        assert b.messages == []
        confirmation = b.adapter.adapter_state["confirmation"]
        assert isinstance(confirmation, dict)
        assert confirmation["account"] == OTHER_ACCOUNT
        assert confirmation["confirmed_at"] is None
        assert f"send {confirmation['code']} to Note to Self" in (
            await b.adapter.attention() or ""
        )

    async def test_an_idle_stream_is_closed_as_soon_as_the_hold_lapses(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """Not at its next event: with the stream open, signal-cli takes the
        account's messages off Signal's servers, keepalives or not."""
        b = await running()
        b.holds = False
        await until(lambda: not fake.connected(ACCOUNT))
        opened = len(fake.stream_requests)
        fake.deliver(ACCOUNT, fake.message(ALICE, "while not held"))
        await asyncio.sleep(0.05)
        assert b.messages == [] and len(fake.stream_requests) == opened
        b.holds = True
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["while not held"]


class TestSending:
    async def test_an_agents_message_is_signed_mentions_by_aci_and_quotes(
        self, running: Open
    ) -> None:
        b = await running()
        b.adapter.prime_mention_targets({"Bob_bbbbbbbb": BOB, "Phone": ALICE_NUMBER})
        ref = await b.adapter.send_message(
            ALICE, "helper", "Hi 😀 @Bob_bbbbbbbb, **done**", f"5:{ALICE}"
        )
        params = b.fake.sent()[-1]
        message = params["message"]
        assert params["account"] == ACCOUNT
        assert params["recipient"] == [ALICE]
        assert "helper" in message and "**" not in message
        start = utf16_len(message[: message.index(MENTION_MARK)])
        assert params["mention"] == [f"{start}:1:{BOB}"]
        assert params["textStyle"]
        assert (params["quoteTimestamp"], params["quoteAuthor"]) == (5, ALICE)
        assert ref is not None and ref.endswith(f":{ACCOUNT}")

    async def test_a_group_send_that_missed_someone_says_so_once(
        self, running: Open
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        b.fake.group(ACCOUNT, GROUP, members=[ALICE, BOB])
        partial = {
            "timestamp": 50,
            "results": [
                {
                    "recipientAddress": {"uuid": ALICE, "number": ALICE_NUMBER},
                    "type": "SUCCESS",
                },
                {
                    "recipientAddress": {"uuid": BOB, "number": "+15550100003"},
                    "type": "UNREGISTERED_FAILURE",
                },
            ],
        }
        b.fake.answer("send", result=partial)
        await b.adapter.send_message(GROUP_CHANNEL, "helper", "first")
        b.fake.answer("send", result=partial)
        await b.adapter.send_message(GROUP_CHANNEL, "helper", "second")
        assert [t for t in b.texts() if "didn't reach" in t] == [
            "⚠️ That message didn't reach 1 person in this group: Signal "
            "couldn't deliver it to them."
        ]
        assert all("0100003" not in t for t in b.texts())

    async def test_an_unregistered_recipient_is_refused_for_good(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer(
            "send",
            error=(
                -1,
                "Failed to send message",
                {
                    "response": {
                        "timestamp": 1,
                        "results": [
                            {
                                "recipientAddress": {
                                    "uuid": ALICE,
                                    "number": ALICE_NUMBER,
                                },
                                "type": "UNREGISTERED_FAILURE",
                            }
                        ],
                    }
                },
            ),
        )
        with pytest.raises(SignalRefused) as refused:
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert SignalAdapter.classify_refusal(refused.value) == "permanent"
        assert not SignalAdapter.refused_as_gone(refused.value)

    @pytest.mark.parametrize(
        ("mode", "who"),
        [("own", "your signal-cli daemon"), ("shared", "server's operator")],
    )
    async def test_a_captcha_is_an_attention_naming_the_command(
        self, running: Open, fake: FakeSignalCli, mode: str, who: str
    ) -> None:
        b = await running(config=own_config(fake) if mode == "own" else shared_config())
        fake.answer(
            "send",
            error=(
                -5,
                "Failed to send message due to rate limiting",
                {
                    "response": {
                        "timestamp": 1,
                        "results": [
                            {
                                "recipientAddress": {"uuid": ALICE},
                                "type": "RATE_LIMIT_FAILURE",
                                "token": "challenge-1",
                                "retryAfterSeconds": 90,
                            }
                        ],
                    }
                },
            ),
        )
        with pytest.raises(SignalThrottled) as throttled:
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert throttled.value.retry_after == 90
        attention = await b.adapter.attention() or ""
        assert who in attention
        if mode == "own":
            assert "submitRateLimitChallenge" in attention
            assert '"challenge-1"' in attention
        else:
            assert "challenge-1" not in attention
        await b.adapter.send_message(ALICE, "helper", "solved")
        assert await b.adapter.attention() is None

    async def test_a_group_the_account_left_is_gone(self, running: Open) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        b.fake.group(ACCOUNT, GROUP, members=[ALICE], member=False)
        with pytest.raises(SignalRefused) as refused:
            await b.adapter.send_message(GROUP_CHANNEL, "helper", "hi")
        assert SignalAdapter.refused_as_gone(refused.value)
        assert SignalAdapter.gone_for_certain(refused.value)
        assert SignalAdapter.classify_refusal(refused.value) == "permanent"
        assert await b.adapter.confirm_gone(GROUP_CHANNEL, refused.value)

    async def test_an_announcement_only_group_is_a_bounded_refusal(
        self, running: Open
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        b.fake.answer(
            "send",
            error=(
                -1,
                f"User is not allowed to send message to group: Team ({GROUP})",
                None,
            ),
        )
        with pytest.raises(SignalRefused) as refused:
            await b.adapter.send_message(GROUP_CHANNEL, "helper", "hi")
        assert SignalAdapter.classify_refusal(refused.value) == "bounded"
        assert "admin" in refused.value.reason

    async def test_a_chat_named_by_a_phone_number_is_refused(
        self, running: Open
    ) -> None:
        b = await running()
        with pytest.raises(SignalRefused, match="not named by an ACI"):
            await b.adapter.send_message(ALICE_NUMBER, "helper", "hi")
        assert b.fake.sent() == []

    async def test_a_daemon_that_cannot_be_reached_is_waited_out(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.unreachable = True
        with pytest.raises(SignalThrottled):
            await b.adapter.send_message(ALICE, "helper", "hi")

    async def test_files_go_in_one_message_as_data_addresses(
        self, running: Open
    ) -> None:
        b = await running()
        await b.adapter.send_attachments(
            ALICE,
            "helper",
            [
                OutboundAttachment(
                    filename="../report;x.pdf", mimetype="application/pdf", data=b"%PDF"
                ),
                OutboundAttachment(
                    filename="chart.png", mimetype="image/png", data=b"png"
                ),
            ],
            caption="Two files",
        )
        (params,) = b.fake.sent()
        assert params["attachment"] == [
            "data:application/pdf;filename=report_x.pdf;base64,"
            + base64.b64encode(b"%PDF").decode(),
            "data:image/png;filename=chart.png;base64,"
            + base64.b64encode(b"png").decode(),
        ]
        assert "Two files" in params["message"]

    async def test_a_private_notice_goes_to_the_persons_direct_chat(
        self, running: Open
    ) -> None:
        b = await running()
        await b.adapter.notify_privately(
            channel_id=GROUP_CHANNEL,
            channel_name="Team",
            user_id=ALICE,
            content="Link your account first.",
            thread_root_id=f"3:{ALICE}",
        )
        (params,) = b.fake.sent()
        assert params["recipient"] == [ALICE]
        assert (
            params["message"] == "About your message in Team: Link your account first."
        )
        assert "quoteTimestamp" not in params


class TestGroups:
    async def test_a_linked_member_adding_the_account_makes_a_room(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.group(ACCOUNT, GROUP, members=[ALICE, BOB], name="Launch")
        b.fake.deliver(
            ACCOUNT, b.fake.message(ALICE, None, group_id=GROUP, group_type="UPDATE")
        )
        await until(lambda: b.app_joins)
        join = b.app_joins[0]
        assert (join.channel_id, join.channel_name, join.added_by_external_user_id) == (
            GROUP_CHANNEL,
            "Launch",
            ALICE,
        )
        b.fake.deliver(ACCOUNT, b.fake.message(BOB, "hello team", group_id=GROUP))
        await until(lambda: b.messages)
        assert b.messages[0].channel_type == "channel_private"
        assert b.messages[0].channel_name == "Launch"
        assert b.fake.sent("quitGroup") == []

    async def test_a_stranger_adding_the_account_is_left(self, running: Open) -> None:
        b = await running()
        b.fake.group(ACCOUNT, GROUP, members=[STRANGER])
        b.fake.deliver(
            ACCOUNT, b.fake.message(STRANGER, None, group_id=GROUP, group_type="UPDATE")
        )
        await until(lambda: b.fake.sent("quitGroup"))
        assert b.app_joins == []

    async def test_an_invite_from_a_linked_member_is_accepted(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.group(ACCOUNT, GROUP, members=[ALICE], pending=[ACCOUNT], member=False)
        b.fake.deliver(
            ACCOUNT, b.fake.message(ALICE, None, group_id=GROUP, group_type="UPDATE")
        )
        await until(lambda: b.app_joins)
        assert b.fake.sent("updateGroup") == [{"groupId": GROUP, "account": ACCOUNT}]

    async def test_an_invite_from_a_stranger_is_declined(self, running: Open) -> None:
        b = await running()
        b.fake.group(
            ACCOUNT, GROUP, members=[STRANGER], pending=[ACCOUNT], member=False
        )
        b.fake.deliver(
            ACCOUNT, b.fake.message(STRANGER, None, group_id=GROUP, group_type="UPDATE")
        )
        await until(lambda: b.fake.sent("quitGroup"))
        assert b.fake.sent("updateGroup") == [] and b.app_joins == []

    async def test_a_message_in_a_group_nobody_brought_it_into_is_not_relayed(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.group(ACCOUNT, GROUP, members=[ALICE])
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, "hello?", group_id=GROUP))
        await until(lambda: b.fake.sent("quitGroup"))
        assert b.messages == []

    async def test_groups_with_no_room_are_left_at_start(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        fake.group(ACCOUNT, GROUP, members=[ALICE])
        fake.group(ACCOUNT, "b3RoZXI=", members=[ALICE])
        fake.group(
            ACCOUNT, "aW52aXRl", members=[ALICE], pending=[ACCOUNT], member=False
        )
        b = await running(bridged=(GROUP_CHANNEL,))
        await until(lambda: b.fake.sent("quitGroup"))
        await asyncio.sleep(0.05)
        assert [p["groupId"] for p in b.fake.sent("quitGroup")] == ["b3RoZXI="]

    async def test_a_bridged_groups_members_name_and_removal(
        self, running: Open
    ) -> None:
        b = await running(bridged=(GROUP_CHANNEL,))
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE], name="Team")
        f.deliver(ACCOUNT, f.message(ALICE, "hi", group_id=GROUP))
        await until(lambda: b.messages)

        f.group(ACCOUNT, GROUP, members=[ALICE, BOB], name="Team two")
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        await until(lambda: b.user_joins and len(b.renames) == 2)
        assert [j.external_user_id for j in b.user_joins] == [BOB]
        # First as it was seen, then the rename.
        assert b.renames == [
            (GROUP_CHANNEL, "Team", "Team"),
            (GROUP_CHANNEL, "Team", "Team two"),
        ]

        f.group(ACCOUNT, GROUP, members=[ALICE], name="Team two")
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        await until(lambda: b.leaves)
        assert [left.external_user_id for left in b.leaves] == [BOB]

        f.group(ACCOUNT, GROUP, members=[ALICE], name="Team two", member=False)
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        await until(lambda: b.removed)
        assert b.removed == [
            InboundChannelRemoved(channel_id=GROUP_CHANNEL, deleted=False)
        ]

    async def test_what_changed_in_a_group_while_switch_was_stopped_is_caught_up(
        self, running: Open
    ) -> None:
        """Bob left and the group was renamed while Switch wasn't reading.
        The update arrives once it reads again, after signal-cli has taken
        it in, so there is nothing to compare it with: the room is lined up
        with the group as it is now, and its name said."""
        b = await running(bridged=(GROUP_CHANNEL,))
        await until(lambda: b.adapter._swept and not b.adapter._tasks)
        syncs: list[list[str]] = []
        b.adapter.set_member_sync_hooks(
            bridged_channels=lambda: b.bridged, request_sync=syncs.append
        )
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE, STRANGER], name="Team two")
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        await until(lambda: b.renames)
        assert b.renames == [(GROUP_CHANNEL, "Team two", "Team two")]
        assert syncs == [[GROUP_CHANNEL]]

        listing = await b.adapter.list_channel_members(
            GROUP_CHANNEL, known_people=[ALICE]
        )
        assert listing is not None and listing.complete
        assert listing.members == {ALICE: "", STRANGER: "signal_cccccccc"}
        assert await b.adapter.list_channel_members(ALICE) is None
        assert b.adapter.can_list_channel_members(GROUP_CHANNEL, "channel_private")
        assert not b.adapter.can_list_channel_members(ALICE, "lobby")
        f.group(ACCOUNT, GROUP, members=[ALICE], name="Team two", member=False)
        assert await b.adapter.list_channel_members(GROUP_CHANNEL) is None

    async def test_an_add_that_failed_on_the_way_is_decided_again_not_left(
        self, running: Open
    ) -> None:
        b = await running()
        await until(lambda: b.adapter._swept and not b.adapter._tasks)
        failures = [ConnectionError("database failing over")]

        async def linked_member(aci: str) -> bool:
            if failures:
                raise failures.pop()
            return aci in b.linked

        b.adapter.set_linked_member_check(linked_member)
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE, BOB], name="Launch")
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        f.deliver(ACCOUNT, f.message(BOB, "hello team", group_id=GROUP))
        await until(lambda: b.messages)
        assert [j.added_by_external_user_id for j in b.app_joins] == [ALICE]
        assert [m.content for m in b.messages] == ["hello team"]
        assert f.sent("quitGroup") == []

    async def test_the_sweep_stays_in_a_group_whose_add_could_not_be_decided(
        self, running: Open
    ) -> None:
        b = await running()
        await until(lambda: b.adapter._swept and not b.adapter._tasks)

        async def linked_member(aci: str) -> bool:
            raise ConnectionError("database down")

        b.adapter.set_linked_member_check(linked_member)
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE])
        f.deliver(ACCOUNT, f.message(ALICE, None, group_id=GROUP, group_type="UPDATE"))
        await until(lambda: GROUP in b.adapter._unsettled)
        await b.adapter._sweep_groups()
        assert f.sent("quitGroup") == []

    def test_a_direct_chat_is_told_from_a_group_by_its_id(self) -> None:
        adapter = SignalAdapter(
            config=SignalConnectionConfig.model_validate(shared_config())
        )
        assert adapter.is_direct_chat(ALICE)
        assert not adapter.is_direct_chat(GROUP_CHANNEL)

    async def test_a_failed_rename_on_first_sight_still_relays_the_message(
        self, running: Open
    ) -> None:
        """The first message in a bridged group after a restart lines its
        room's name up, which reads and writes the database: a blip there
        loses the name for now, never the message."""
        b = await running(bridged=(GROUP_CHANNEL,))
        await until(lambda: b.adapter._swept and not b.adapter._tasks)

        async def failing_over(channel_id: str, old: str, new: str) -> None:
            raise ConnectionError("database failing over")

        b.adapter.set_channel_rename_handler(failing_over)
        f = b.fake
        f.group(ACCOUNT, GROUP, members=[ALICE], name="Team")
        f.deliver(ACCOUNT, f.message(ALICE, "hello team", group_id=GROUP))
        await until(lambda: b.messages)
        assert [m.content for m in b.messages] == ["hello team"]

    async def test_a_group_that_fails_in_the_sweep_leaves_the_rest_swept(
        self, running: Open, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        b = await running()
        await until(lambda: b.adapter._swept and not b.adapter._tasks)
        f = b.fake
        f.group(ACCOUNT, "Zmlyc3Q=", members=[STRANGER])
        f.group(ACCOUNT, "c2Vjb25k", members=[STRANGER])
        session = b.adapter._session
        assert session is not None
        real = session.call
        timeouts = [httpx.ReadTimeout("no answer")]

        async def call(method: str, params: Any, **kwargs: Any) -> object:
            if method == "quitGroup" and timeouts:
                raise timeouts.pop()
            return await real(method, params, **kwargs)

        monkeypatch.setattr(session, "call", call)
        b.adapter._contacts = None
        await b.adapter._sweep_groups()
        assert [p["groupId"] for p in f.sent("quitGroup")] == ["c2Vjb25k"]
        assert b.adapter._contacts is not None


class TestWorking:
    async def test_typing_is_kept_up_while_the_turn_is_open(
        self, running: Open
    ) -> None:
        b = await running()
        ref = f"100:{ALICE}"
        await b.adapter.mark_activity(
            ALICE, ref, agent_name="helper", mark="working", on=True
        )
        await until(lambda: len(b.fake.sent("sendTyping")) >= 3)
        reaction = b.fake.sent("sendReaction")[-1]
        assert reaction == {
            "recipient": [ALICE],
            "emoji": "👀",
            "targetAuthor": ALICE,
            "targetTimestamp": 100,
            "remove": False,
            "account": ACCOUNT,
        }
        assert b.fake.sent("sendReceipt") == [
            {
                "recipient": ALICE,
                "targetTimestamp": [100],
                "type": "read",
                "account": ACCOUNT,
            }
        ]
        await b.adapter.mark_activity(
            ALICE, ref, agent_name="helper", mark="working", on=False
        )
        assert b.fake.sent("sendTyping")[-1]["stop"] is True
        assert b.fake.sent("sendReaction")[-1]["remove"] is True
        count = len(b.fake.sent("sendTyping"))
        await asyncio.sleep(0.05)
        assert len(b.fake.sent("sendTyping")) == count

    async def test_a_ref_that_is_not_signals_is_refused(self, running: Open) -> None:
        b = await running()
        with pytest.raises(ActivityMarkRefused):
            await b.adapter.mark_activity(
                ALICE, "nope", agent_name="helper", mark="working", on=True
            )


class TestCards:
    async def test_a_single_choice_is_text_then_a_poll_and_a_vote_answers_it(
        self, running: Open
    ) -> None:
        b = await running()
        ref = await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))
        (text,) = b.texts()
        assert "Write the file?" in text and "Allow" in text
        (poll,) = b.fake.sent("sendPollCreate")
        assert poll["question"] == "Write the file?"
        assert poll["option"] == ["1. Allow", "2. Deny"]
        assert poll["noMulti"] is True
        assert ref.endswith(f":{ACCOUNT}")

        vote = {
            "authorUuid": ACCOUNT,
            "targetSentTimestamp": timestamp_of(ref),
            "optionIndexes": [],
            "voteCount": 1,
        }
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, None, pollVote=vote))
        b.fake.deliver(
            ACCOUNT,
            b.fake.message(
                ALICE, None, pollVote={**vote, "optionIndexes": [1], "voteCount": 2}
            ),
        )
        await until(lambda: b.interactions)
        await asyncio.sleep(0.02)
        (pressed,) = b.interactions
        assert (
            pressed.action_id,
            pressed.value,
            pressed.picked,
            pressed.message_ref,
        ) == (
            position_action(2),
            "tok",
            ["2"],
            ref,
        )

    async def test_a_vote_on_a_poll_it_no_longer_remembers_asks_by_its_post(
        self, running: Open
    ) -> None:
        b = await running()
        vote = {
            "authorUuid": ACCOUNT,
            "targetSentTimestamp": 1_700_000_000_000,
            "optionIndexes": [0],
            "voteCount": 1,
        }
        b.fake.deliver(ACCOUNT, b.fake.message(ALICE, None, pollVote=vote))
        await until(lambda: b.interactions)
        (pressed,) = b.interactions
        assert (
            pressed.action_id,
            pressed.value,
            pressed.picked,
            pressed.message_ref,
        ) == (PICKS_ACTION, "", ["1"], f"1700000000000:{ACCOUNT}")

    async def test_the_outcome_is_said_and_the_poll_closed(self, running: Open) -> None:
        b = await running()
        ref = await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))
        await b.adapter.post_request_outcome(ALICE, "helper", settled_card(), ref, None)
        assert b.fake.sent()[-1]["quoteTimestamp"] == timestamp_of(ref)
        assert b.fake.sent("sendPollTerminate") == [
            {
                "recipient": [ALICE],
                "pollTimestamp": timestamp_of(ref),
                "account": ACCOUNT,
            }
        ]

    @pytest.mark.parametrize(
        "drawn",
        [
            card("Red", "Green", kind="questions", multi=True),
            card(*[f"Option {i}" for i in range(11)]),
            card("Only one"),
        ],
        ids=["multi-select", "eleven-options", "one-option"],
    )
    async def test_what_a_poll_cannot_answer_stays_numbered_text(
        self, running: Open, drawn: RequestCard
    ) -> None:
        b = await running()
        await b.adapter.post_rich(ALICE, "helper", drawn)
        assert b.fake.sent("sendPollCreate") == []
        assert len(b.texts()) == 1

    async def test_polls_in_direct_chats_can_be_switched_off(
        self, running: Open, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(FastSignalAdapter, "POLLS_IN_DIRECT_CHATS", False)
        b = await running(bridged=(GROUP_CHANNEL,))
        b.fake.group(ACCOUNT, GROUP, members=[ALICE])
        await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))
        assert b.fake.sent("sendPollCreate") == []
        await b.adapter.post_rich(GROUP_CHANNEL, "helper", card("Allow", "Deny"))
        assert b.fake.sent("sendPollCreate")[-1]["groupId"] == GROUP

    async def test_a_direct_prompt_is_a_poll_settled_with_a_reply(
        self, running: Open
    ) -> None:
        b = await running()
        assert b.adapter.direct_prompt_unavailable() is None
        ref = await b.adapter.send_direct_prompt(
            STRANGER,
            DirectPrompt(
                text="Is this you?", token="ptok", labels=("12", "34", "None")
            ),
        )
        assert b.fake.sent("sendPollCreate")[-1]["option"] == [
            "1. 12",
            "2. 34",
            "3. None",
        ]
        assert b.adapter.direct_prompt_link(ref) == f"https://signal.me/#p/{NUMBER}"
        await b.adapter.settle_direct_prompt(ref, "Linked.")
        assert b.fake.sent()[-1]["message"] == "Linked."
        assert b.fake.sent()[-1]["quoteTimestamp"] == timestamp_of(ref)
        assert len(b.fake.sent("sendPollTerminate")) == 1

    async def test_a_quiet_copys_poll_is_handed_to_the_holder(
        self, running: Open
    ) -> None:
        b = await running(listening=False)
        ref = await b.adapter.send_direct_prompt(
            STRANGER,
            DirectPrompt(text="Is this you?", token="ptok", labels=("12", "34")),
        )
        assert b.relayed == [
            {"kind": "signal_poll", "ref": ref, "token": "ptok", "channel": STRANGER}
        ]
        assert b.fake.stream_requests == []

        holder = await running()
        await holder.adapter.receive_relayed(b.relayed[0])
        vote = {
            "authorUuid": ACCOUNT,
            "targetSentTimestamp": timestamp_of(ref),
            "optionIndexes": [0],
        }
        holder.fake.deliver(ACCOUNT, holder.fake.message(STRANGER, None, pollVote=vote))
        await until(lambda: holder.interactions)
        assert holder.interactions[0].value == "ptok"


class _TimesOut(httpx.AsyncByteStream):
    """An event stream that sends nothing, as one a proxy buffers, until
    it times out."""

    def __init__(self, after: float) -> None:
        self._after = after

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await asyncio.sleep(self._after)
        raise httpx.ReadTimeout("nothing arrived, not even a keepalive")
        yield b""


def _streams_time_out(fake: FakeSignalCli, *, after: float) -> None:
    """Every event stream opens, then times out `after` seconds later;
    calls are answered as ever."""
    handle = fake.transport.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/events":
            fake.stream_requests.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_TimesOut(after),
            )
        return await handle(request)  # type: ignore[no-any-return,misc]

    fake.transport.handler = handler  # type: ignore[assignment]


class _OneBridge:
    """The lifecycle as the gateway asks it, running one bridge's adapter."""

    def __init__(self, adapter: SignalAdapter) -> None:
        self._adapter = adapter

    def get_adapter(self, bridge_id: str) -> SignalAdapter:
        return self._adapter


class TestQuietCopy:
    """The gateway asks whichever process serves the request, which may run
    the bridge quietly: what it says is read from the row, as the holder
    last saved it."""

    async def test_a_quiet_copy_says_what_the_holder_says(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        quiet = await running(config=shared_config(), state={}, listening=False)
        holder = await running(config=shared_config(), state={})
        row = SimpleNamespace(id="bridge-1", adapter_state=holder.saved[-1])
        confirmation = holder.saved[-1]["confirmation"]
        assert isinstance(confirmation, dict)
        code = confirmation["code"]

        note = await _attention(row, _OneBridge(quiet.adapter))  # type: ignore[arg-type]
        assert note == await holder.adapter.attention()
        assert note == (
            f"Confirm this Signal account from its phone: send {code} to Note to "
            "Self in Signal."
        )

        fake.deliver(ACCOUNT, fake.note_to_self(ACCOUNT, code))
        await until(lambda: holder.adapter._confirmed)
        unconfirmed_row = row
        row = SimpleNamespace(id="bridge-1", adapter_state=holder.saved[-1])
        assert await _attention(row, _OneBridge(quiet.adapter)) is None  # type: ignore[arg-type]

        # The holder's own memory is what the row was saved from: an older
        # row read by a slow request never takes it back.
        assert (
            await _attention(unconfirmed_row, _OneBridge(holder.adapter))  # type: ignore[arg-type]
            is None
        )
        assert holder.adapter._confirmed
        await quiet.adapter.stop()
        assert quiet.saved == []

    async def test_a_quiet_copy_started_unconfirmed_is_not_overdue_once_confirmed(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        issued = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
        unconfirmed: dict[str, object] = {
            "confirmation": {
                "code": "654321",
                "account": ACCOUNT,
                "issued_at": issued,
                "confirmed_at": None,
            }
        }
        lost = False

        async def relink_needed(tenant_id: str, aci: str) -> bool:
            return lost

        quiet = await running(
            config=shared_config(), state=unconfirmed, listening=False
        )
        quiet.adapter.set_tenant_id("t-1")
        quiet.adapter.set_relink_check(relink_needed)
        holder = await running(config=shared_config(), state=unconfirmed)
        fake.deliver(ACCOUNT, fake.note_to_self(ACCOUNT, "654321"))
        await until(lambda: holder.adapter._confirmed)
        row = SimpleNamespace(id="bridge-1", adapter_state=holder.saved[-1])
        lifecycle = _OneBridge(quiet.adapter)

        assert await _attention(row, lifecycle) is None  # type: ignore[arg-type]
        assert await _attention_action(row, lifecycle) is None  # type: ignore[arg-type]

        lost = True
        quiet.adapter._relink_asked_at = None
        assert await _attention_action(row, lifecycle) == "link_again"  # type: ignore[arg-type]
        note = await _attention(row, lifecycle)  # type: ignore[arg-type]
        assert note is not None and "Link it again from its phone" in note
        assert "within a day" not in note
        await quiet.adapter.stop()
        assert quiet.saved == []


class TestPeopleAndChannels:
    async def test_the_phones_contacts_are_never_greeted(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        fake.accounts[ACCOUNT].contacts = [
            {"number": ALICE_NUMBER, "uuid": ALICE, "givenName": "Alice"},
            {"number": None, "uuid": BOB, "nickGivenName": "Bobby"},
        ]
        b = await running()
        assert not await b.adapter.may_greet(ALICE)
        assert not await b.adapter.may_greet(BOB)
        assert await b.adapter.may_greet(STRANGER)

    async def test_who_signal_cli_lists_for_its_own_reasons_is_still_greeted(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """signal-cli lists as a contact anyone whose chat has disappearing
        messages on, and anyone the account has written to: the hello itself
        makes the stranger one. Neither is someone the phone knows."""
        fake.accounts[ACCOUNT].contacts = [
            {"uuid": BOB, "messageExpirationTime": 604800, "profileSharing": False}
        ]
        b = await running()
        await b.adapter.admin_message(STRANGER, b.adapter.lobby_notice("start"))
        assert {c["uuid"] for c in fake.accounts[ACCOUNT].contacts} == {BOB, STRANGER}
        b.adapter._contacts = None
        assert await b.adapter.may_greet(STRANGER)
        assert await b.adapter.may_greet(BOB)

    async def test_nobody_is_greeted_when_the_contacts_cannot_be_read(
        self, running: Open
    ) -> None:
        b = await running()
        await until(lambda: b.fake.sent("listContacts"))
        b.adapter._contacts = None
        b.fake.answer("listContacts", error=(-3, "IO error", None))
        assert not await b.adapter.may_greet(STRANGER)

    async def test_only_a_group_the_account_is_in_can_be_bound(
        self, running: Open
    ) -> None:
        b = await running()
        with pytest.raises(ChannelNotBindable):
            await b.adapter.require_bindable_channel(ALICE)
        with pytest.raises(ChannelNotBindable):
            await b.adapter.require_bindable_channel(GROUP_CHANNEL)
        b.fake.group(ACCOUNT, GROUP, members=[ALICE])
        await b.adapter.require_bindable_channel(GROUP_CHANNEL)

    async def test_erasing_a_person_forgets_them_on_this_account_only(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        await b.adapter.forget_person(ALICE.upper())
        assert fake.sent("removeContact") == [
            {"recipient": ALICE, "forget": True, "account": ACCOUNT}
        ]
        with pytest.raises(ValueError):
            await b.adapter.forget_person(ALICE_NUMBER)

    async def test_erasing_a_person_drops_their_handle(self, running: Open) -> None:
        b = await running()
        handle = b.adapter._remember(ALICE, "Alice")
        await b.adapter.forget_person(ALICE)
        assert ALICE not in b.adapter._handles
        assert handle not in b.adapter._people

    async def test_erasing_a_person_drops_the_profile_switch_kept_for_them(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        fake.deliver(ACCOUNT, fake.message(STRANGER, "hello", name="Dana Smith"))
        await until(lambda: b.messages)
        assert STRANGER in b.adapter._recipients
        await b.adapter.forget_person(STRANGER)
        assert STRANGER not in b.adapter._recipients

    @pytest.mark.parametrize(
        ("config", "account"), [("shared", ACCOUNT), ("own", NUMBER)]
    )
    async def test_a_connection_that_never_started_still_forgets_them(
        self, fake: FakeSignalCli, config: str, account: str
    ) -> None:
        """Where an erasure runs, the bridge may not be running: its start
        failed, or it is still starting. A copy built from its row and never
        started reaches the account, the official app's through the daemon
        handed to it, an own connection's daemon for this call alone."""
        adapter = SignalAdapter(
            config=SignalConnectionConfig.model_validate(
                shared_config() if config == "shared" else own_config(fake)
            )
        )
        adapter.set_outbound_policy(OutboundPolicy.parse("signal-cli.test"))
        if config == "shared":
            _attach_as_installer(adapter, fake, holder="this_connection")
        await adapter.forget_person(ALICE)
        assert fake.sent("removeContact") == [
            {"recipient": ALICE, "forget": True, "account": account}
        ]

    @pytest.mark.parametrize("holder", ["nobody", "another_connection"])
    @pytest.mark.parametrize("started", [True, False])
    async def test_an_account_this_connection_no_longer_holds_is_left_alone(
        self,
        running: Open,
        fake: FakeSignalCli,
        caplog: pytest.LogCaptureFixture,
        holder: AccountHolder,
        started: bool,
    ) -> None:
        """A connection left over after its install ended, running or built
        from its row for the erasure, while the account is gone from the
        daemon, or linked again under the same ACI into another workspace:
        nothing of that workspace's is touched, and the erasure is done,
        since what is on the account is no longer this connection's."""
        if started:
            adapter: SignalAdapter = (
                await running(config=shared_config(), holder=holder)
            ).adapter
        else:
            adapter = SignalAdapter(
                config=SignalConnectionConfig.model_validate(shared_config())
            )
            _attach_as_installer(adapter, fake, holder=holder)
        handle = adapter._remember(ALICE, "Alice")
        with caplog.at_level(logging.DEBUG):
            await adapter.forget_person(ALICE)
        assert fake.sent("removeContact") == []
        assert ALICE not in adapter._handles and handle not in adapter._people
        assert ALICE not in caplog.text
        if holder == "another_connection":
            assert f"for bridge {BRIDGE}: another connection's install" in (caplog.text)

    @pytest.mark.parametrize("started", [True, False])
    async def test_an_account_the_daemon_could_not_delete_is_not_taken_for_gone(
        self,
        running: Open,
        fake: FakeSignalCli,
        caplog: pytest.LogCaptureFixture,
        started: bool,
    ) -> None:
        """The disconnect ended the install, but the daemon couldn't delete
        the account, so the person is still on it and can't be reached: the
        erasure says so rather than finishing as if nothing were left."""
        if started:
            adapter: SignalAdapter = (
                await running(config=shared_config(), holder="deleting")
            ).adapter
        else:
            adapter = SignalAdapter(
                config=SignalConnectionConfig.model_validate(shared_config())
            )
            _attach_as_installer(adapter, fake, holder="deleting")
        adapter._remember(ALICE, "Alice")
        with (
            caplog.at_level(logging.DEBUG),
            pytest.raises(BridgeOperationError) as raised,
        ):
            await adapter.forget_person(ALICE)
        assert "couldn't delete it" in str(raised.value)
        assert ALICE not in str(raised.value) and ALICE not in caplog.text
        assert fake.sent("removeContact") == []
        assert ALICE not in adapter._handles

    @pytest.mark.parametrize("started", [True, False])
    async def test_a_connection_from_an_earlier_release_forgets_no_one(
        self,
        running: Open,
        fake: FakeSignalCli,
        caplog: pytest.LogCaptureFixture,
        started: bool,
    ) -> None:
        """Its people are known by phone number, and its daemon was someone's
        own phone, which it no longer runs on: the erasure is done, and the
        number is in no log and no error."""
        legacy = {
            "daemon_url": DAEMON_URL,
            "account": NUMBER,
            "allowed_senders": [ALICE_NUMBER],
            "default_agent": "helper",
        }
        if started:
            adapter: SignalAdapter = (await running(config=legacy)).adapter
        else:
            adapter = SignalAdapter(
                config=SignalConnectionConfig.model_validate(legacy)
            )
            adapter.set_outbound_policy(OutboundPolicy.parse("signal-cli.test"))
        assert adapter._config.pre_v5
        with caplog.at_level(logging.DEBUG):
            await adapter.forget_person(ALICE_NUMBER)
            await adapter.forget_person(ALICE)
        assert fake.calls == []
        assert ALICE_NUMBER.lstrip("+") not in caplog.text
        assert "set up by an earlier release" in caplog.text

    async def test_a_phone_number_is_refused_without_being_repeated(
        self, running: Open
    ) -> None:
        b = await running()
        with pytest.raises(ValueError) as refused:
            await b.adapter.forget_person(ALICE_NUMBER)
        assert ALICE_NUMBER not in str(refused.value)
        assert ALICE_NUMBER.lstrip("+") not in str(refused.value)

    async def test_without_the_servers_daemon_forgetting_them_fails_loudly(
        self, fake: FakeSignalCli
    ) -> None:
        adapter = SignalAdapter(
            config=SignalConnectionConfig.model_validate(shared_config())
        )
        with pytest.raises(RuntimeError, match="not turned on here"):
            await adapter.forget_person(ALICE)
        assert fake.sent("removeContact") == []

    async def test_the_lobby_hello_points_at_linking(self, running: Open) -> None:
        b = await running()
        assert "isn't linked to your Switch account" in b.adapter.lobby_notice("start")
        assert await b.adapter.home_deeplink() == f"https://signal.me/#p/{NUMBER}"


class TestHealth:
    async def test_an_own_daemon_that_lost_the_account_asks_to_link_again(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer("send", error=(-32602, "Specified account does not exist", None))
        with pytest.raises(SignalDaemonError):
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert "Link the phone to the daemon again" in (
            await b.adapter.attention() or ""
        )

    async def test_the_account_answering_again_clears_link_again(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer("send", error=(-32602, "Specified account does not exist", None))
        with pytest.raises(SignalDaemonError):
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert await b.adapter.attention_action() == "link_again_own_daemon"
        await b.adapter.send_message(ALICE, "helper", "hi")
        assert await b.adapter.attention() is None
        assert await b.adapter.attention_action() is None

    async def test_an_own_daemon_without_the_account_at_start_waits_for_it(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        account = fake.accounts.pop(ACCOUNT)
        b = await running()
        assert b.adapter._session is None
        assert "Link the phone to the daemon again" in (
            await b.adapter.attention() or ""
        )
        assert fake.stream_requests == []
        fake.accounts[ACCOUNT] = account
        await until(lambda: fake.connected(ACCOUNT))
        assert await b.adapter.attention() is None

    async def test_a_shared_daemons_outage_is_not_the_workspaces(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        fake.answer("listAccounts", result=[])
        b = await running(config=shared_config())
        assert await b.adapter.attention() is None
        fake.answer("send", error=(-32602, "Specified account does not exist", None))
        with pytest.raises(SignalDaemonError):
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert await b.adapter.attention() is None

    async def test_a_shared_connection_without_the_servers_daemon_is_paused(
        self, fake: FakeSignalCli
    ) -> None:
        b = await connect(fake, config=shared_config(), attach=False)
        attention = await b.adapter.attention()
        assert attention is not None
        assert "SIGNAL_DAEMON_URL" in attention
        # Disconnecting works without the daemon, and leaves the account.
        assert "Installed apps" not in attention
        assert "Disconnect… in its menu under Messaging apps on the dashboard" in (
            attention
        )
        assert "Disconnect app… on Console's Messaging apps card" in attention
        assert "the operator has to" in attention
        # Linking again would not help: the server has no daemon to link to.
        assert await b.adapter.attention_action() is None
        assert b.adapter._session is None

    async def test_a_lost_own_account_asks_to_link_again(
        self, fake: FakeSignalCli
    ) -> None:
        del fake.accounts[ACCOUNT]
        b = await connect(fake, listening=False)
        assert await b.adapter.attention_action() == "link_again_own_daemon"

    async def test_the_phones_confirmation_is_not_a_reason_to_link_again(
        self, fake: FakeSignalCli
    ) -> None:
        b = await connect(fake, config=shared_config(), state={})
        assert await b.adapter.attention() is not None
        assert await b.adapter.attention_action() is None

    async def test_the_health_checks_verdict_asks_to_link_again(
        self, fake: FakeSignalCli
    ) -> None:
        asked: list[tuple[str, str]] = []
        lost = False

        async def relink_needed(tenant_id: str, aci: str) -> bool:
            asked.append((tenant_id, aci))
            return lost

        b = await connect(fake, config=shared_config())
        b.adapter.set_tenant_id("t-1")
        b.adapter.set_relink_check(relink_needed)
        assert await b.adapter.attention_action() is None
        lost = True
        # Asked at most every RELINK_CHECK_SECONDS, so the verdict waits.
        assert await b.adapter.attention_action() is None
        b.adapter._relink_asked_at = None
        assert await b.adapter.attention_action() == "link_again"
        attention = await b.adapter.attention()
        assert attention is not None and "link" in attention.lower()
        assert asked[0] == ("t-1", ACCOUNT)

    async def test_an_own_connection_never_asks_the_health_check(
        self, fake: FakeSignalCli
    ) -> None:
        async def relink_needed(tenant_id: str, aci: str) -> bool:
            raise AssertionError("an own daemon is not the server's to check")

        b = await connect(fake)
        b.adapter.set_tenant_id("t-1")
        b.adapter.set_relink_check(relink_needed)
        assert await b.adapter.attention_action() is None

    async def test_only_a_shared_connection_takes_the_servers_daemon(
        self, fake: FakeSignalCli
    ) -> None:
        adapter = SignalAdapter(
            config=SignalConnectionConfig.model_validate(own_config(fake))
        )
        with pytest.raises(ValueError):
            adapter.attach_shared_connection(fake.daemon())

    async def test_withdrawing_a_shared_connection_deletes_its_account(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running(config=shared_config())
        await b.adapter.withdraw([])
        assert fake.sent("deleteLocalAccountData") == [
            {"ignoreRegistered": True, "account": ACCOUNT}
        ]
        assert ACCOUNT not in fake.accounts

    async def test_withdrawing_an_own_connection_leaves_its_account(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        b = await running()
        await b.adapter.withdraw([])
        assert fake.sent("deleteLocalAccountData") == []

    async def test_withdrawing_leaves_an_account_another_connection_holds(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """A leftover connection deleted after its account was linked into
        another workspace must not take the account from that one."""
        b = await running(config=shared_config(), holder="another_connection")
        await b.adapter.withdraw([])
        assert fake.sent("deleteLocalAccountData") == []
        assert ACCOUNT in fake.accounts
        assert (TENANT, ACCOUNT, BRIDGE) in b.holder_asked

    @pytest.mark.parametrize("holder", ["nobody", "another_connection"])
    async def test_a_connection_that_lost_its_install_reads_nothing(
        self, running: Open, fake: FakeSignalCli, holder: AccountHolder
    ) -> None:
        """A bridge can outlive its install, and the account come back under
        the same ACI in another workspace: no stream is opened for it until
        its own install holds the account again."""
        b = await running(config=shared_config(), holder=holder)
        await until(lambda: len(b.holder_asked) >= 3)
        assert not fake.connected(ACCOUNT)
        attention = await b.adapter.attention()
        assert attention is not None and "no longer reads" in attention

        b.holder = "this_connection"
        await until(lambda: fake.connected(ACCOUNT))
        assert "no longer reads" not in (await b.adapter.attention() or "")

    @pytest.mark.parametrize("holder", ["nobody", "another_connection"])
    @pytest.mark.parametrize("listening", [True, False])
    async def test_a_connection_that_lost_its_install_sends_nothing(
        self,
        running: Open,
        fake: FakeSignalCli,
        holder: AccountHolder,
        listening: bool,
    ) -> None:
        """Nor does it send, in any copy: an agent's reply in one of its
        rooms would go out from the account as the workspace that holds it
        now. The room is told, and stays linked."""
        b = await running(config=shared_config(), holder=holder, listening=listening)
        for send in (
            lambda: b.adapter.send_message(ALICE, "helper", "hi from workspace 1"),
            lambda: b.adapter.admin_message(GROUP_CHANNEL, "a notice"),
        ):
            with pytest.raises(SignalRefused) as refused:
                await send()
            assert SignalAdapter.classify_refusal(refused.value) == "bounded"
            assert not SignalAdapter.refused_as_gone(refused.value)
            assert "another workspace now holds it" in refused.value.reason
            assert "Delete this connection" in refused.value.reason
        with pytest.raises(ActivityMarkRefused):
            await b.adapter.mark_activity(
                ALICE, f"5:{ALICE}", agent_name="helper", mark="working", on=True
            )
        await asyncio.sleep(0.05)
        assert [name for name, _ in fake.calls if name in adapter_module._SENDS] == []

    async def test_a_send_asks_who_holds_the_account_at_most_every_minute(
        self, running: Open, fake: FakeSignalCli, clock: Clock
    ) -> None:
        """Sends go out while this connection's install holds the account,
        on what was last asked: a send reads nothing for it within
        `HOLDER_CHECK_SECONDS`, and sees a change once that has passed."""
        b = await running(config=shared_config(), listening=False)
        await b.adapter.send_message(ALICE, "helper", "one")
        asked = len(b.holder_asked)
        assert asked == 1
        b.holder = "another_connection"
        await b.adapter.send_message(ALICE, "helper", "two")
        assert len(b.holder_asked) == asked
        clock.ahead += adapter_module.HOLDER_CHECK_SECONDS
        with pytest.raises(SignalRefused):
            await b.adapter.send_message(ALICE, "helper", "three")
        b.holder = "this_connection"
        with pytest.raises(SignalRefused):
            await b.adapter.send_message(ALICE, "helper", "four")
        clock.ahead += adapter_module.HOLDER_CHECK_SECONDS
        await b.adapter.send_message(ALICE, "helper", "five")
        sent = [str(p["message"]) for p in fake.sent("send")]
        assert [t.rsplit(" ", 1)[-1] for t in sent] == ["one", "two", "five"]

    async def test_a_send_trusts_what_the_stream_was_last_told(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The listening copy asked before it opened the stream; its first
        send asks nothing more."""
        b = await running(config=shared_config())
        asked = len(b.holder_asked)
        assert asked >= 1
        await b.adapter.send_message(ALICE, "helper", "hi")
        assert len(b.holder_asked) == asked
        assert len(fake.sent("send")) == 1

    @pytest.mark.parametrize("holder", ["nobody", "another_connection"])
    async def test_quiet_copies_say_a_lost_install_until_it_is_back(
        self, running: Open, fake: FakeSignalCli, holder: AccountHolder
    ) -> None:
        """Only the listening copy asks who holds the account; the gateway
        asks whichever copy serves the request, and a quiet copy says what
        the holder stored."""
        b = await running(config=shared_config(), holder=holder)
        quiet = await running(config=shared_config(), listening=False)
        await until(lambda: b.adapter.adapter_state.get("install_missing") is True)
        row = SimpleNamespace(id=BRIDGE, adapter_state=b.saved[-1])
        note = await _attention(row, _OneBridge(quiet.adapter))  # type: ignore[arg-type]
        assert note is not None and "no longer reads" in note

        b.holder = "this_connection"
        await until(lambda: fake.connected(ACCOUNT))
        assert b.adapter.adapter_state.get("install_missing") is False
        row = SimpleNamespace(id=BRIDGE, adapter_state=b.saved[-1])
        assert "no longer reads" not in (
            await _attention(row, _OneBridge(quiet.adapter)) or ""  # type: ignore[arg-type]
        )
        assert quiet.saved == []

    async def test_an_install_back_whose_save_failed_is_saved_as_the_stream_reads(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """The stream opens without waiting on that save, and nothing asks
        who holds the account again until it reconnects, which can be days:
        until it is saved, quiet copies tell the admin a working connection
        was disconnected."""
        b = await running(config=shared_config(), holder="nobody")
        await until(lambda: b.adapter.adapter_state.get("install_missing") is True)
        refused: list[dict[str, object]] = []

        async def refuse_the_first_clear(state: dict[str, object]) -> None:
            if state.get("install_missing") is False and not refused:
                refused.append(state)
                raise RuntimeError("the database is away")
            b.saved.append(state)

        b.adapter.set_adapter_state_persister(refuse_the_first_clear)
        b.holder = "this_connection"
        await until(lambda: fake.connected(ACCOUNT))
        assert refused

        fake.deliver(ACCOUNT, fake.message(ALICE, "hello"))
        await until(lambda: b.messages)
        assert b.adapter.adapter_state.get("install_missing") is False
        assert b.saved[-1].get("install_missing") is False


class TestNumberless:
    @pytest.mark.parametrize("mode", ["own", "shared"])
    async def test_a_numberless_account_streams_and_sends_by_its_aci(
        self, running: Open, numberless: FakeSignalCli, mode: str
    ) -> None:
        config = (
            own_config(numberless, ACCOUNT.replace("-", "").upper())
            if mode == "own"
            else shared_config(None)
        )
        b = await running(config=config)
        assert numberless.stream_requests[-1].url.params["account"] == ACCOUNT
        numberless.deliver(ACCOUNT, numberless.message(ALICE, "hello"))
        await until(lambda: b.messages)
        assert b.messages[0].channel_id == ALICE
        ref = await b.adapter.send_message(ALICE, "helper", "hi")
        assert ref is not None and ref.endswith(f":{ACCOUNT}")
        assert numberless.sent()[-1]["account"] == ACCOUNT
        assert await b.adapter.home_deeplink() is None
        assert b.adapter.direct_prompt_link(ref) is None

    async def test_a_numberless_account_is_confirmed_by_its_aci(
        self, running: Open, numberless: FakeSignalCli
    ) -> None:
        b = await running(config=shared_config(None), state={})
        confirmation = b.saved[-1]["confirmation"]
        assert isinstance(confirmation, dict)
        numberless.deliver(
            ACCOUNT, numberless.note_to_self(ACCOUNT, confirmation["code"])
        )
        await until(lambda: b.adapter._confirmed)

    async def test_a_numberless_accounts_captcha_names_it_by_aci(
        self, running: Open, numberless: FakeSignalCli
    ) -> None:
        b = await running(config=own_config(numberless, ACCOUNT))
        numberless.answer(
            "send",
            error=(
                -5,
                "rate limited",
                {
                    "response": {
                        "timestamp": 1,
                        "results": [
                            {
                                "recipientAddress": {"uuid": ALICE},
                                "type": "RATE_LIMIT_FAILURE",
                                "token": "t-1",
                            }
                        ],
                    }
                },
            ),
        )
        with pytest.raises(SignalThrottled):
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert f'params account "{ACCOUNT}"' in (await b.adapter.attention() or "")
