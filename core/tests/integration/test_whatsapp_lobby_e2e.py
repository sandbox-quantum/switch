"""A WhatsApp chat is the lobby, end to end through Meta's signed webhooks.

Every WhatsApp chat is one person writing to the business number, so the
bridge treats each one as the lobby, as a direct chat with the Telegram bot
is. This drives the genuine path: a WhatsApp connection registered the way an
admin connects one (its credentials checked against Graph), signed webhooks
posted to the connection's own address through the real route, the real
bridge lifecycle holding the bridge, the WhatsApp adapter and
`CollaborationCore`, down to the rows in Postgres under the restricted role.
Only Graph, Meta's HTTP API, is faked, so what is asserted of it is what Meta
would be asked to send.

What it asserts is what the lobby promises. A stranger is told once how to
link their account and gets no room, and nothing they wrote is kept as a
message. A command from a stranger is answered with the lobby's hello, every
time, and makes no room either. A person who links their WhatsApp account
from the chat and has a switch-buddy gets a direct room owned by them with
only the buddy in it, and what they write lands there. Nobody's message is
marked read just for arriving.

And what the buddy's room is told when WhatsApp will not carry a reply: a
refusal once, however many replies it refuses, until one gets through; a
message WhatsApp accepted and failed later, once, however often Meta repeats
the status; and nothing at all for an account rate limit, which only delays
the reply.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, NamedTuple

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from switch_core.bridges.agent.protocol.types import IntegrationProfile
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.webhooks import (
    BridgeWebhookService,
    create_bridge_webhook_router,
    webhook_path,
)
from switch_core.bridges.collaboration.whatsapp import adapter as whatsapp_adapter
from switch_core.bridges.collaboration.whatsapp.adapter import (
    SIGNATURE_HEADER,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
    sign,
)
from switch_core.bridges.collaboration.whatsapp.errors import WINDOW_CLOSED
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ExternalUser,
    ExternalUserClaim,
    Message,
    MessagingEventReceipt,
    Organization,
    Room,
    TemplateInstall,
    TemplateInstallResource,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.telemetry.buddies import BUDDY_KEY, BUDDY_TEMPLATE_ID
from switch_core.tenant_context import no_tenant, tenant_scope
from tests.integration.conftest import Harness, SessionEnv, wire_admin_client
from tests.switch_core.bridges.collaboration.test_whatsapp_adapter import (
    API,
    CONFIG,
    OK,
    PERSON,
    PERSON_ID,
    PHONE_NUMBER_ID,
    FakeGraph,
    answers,
    failed_status,
    graph,
    inbound,
    phone_number_read,
    refusing,
    token_described,
)

__all__ = ["graph"]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.collaboration_bridges,
    pytest.mark.asyncio(loop_scope="session"),
]

_ORIGIN = "https://switch.example"

_PROFILE = IntegrationProfile(
    connection_model="session_passive",
    message_exchange=True,
    pre_invocation_mediation=[],
    post_invocation_mediation=[],
    event_reporting=[],
)


class _Person(NamedTuple):
    """Someone writing to the business number, as WhatsApp names them."""

    user_id: str
    phone: str
    name: str


ADA = _Person(user_id=PERSON_ID, phone=PERSON, name="Ada Lovelace")
STRANGER = _Person(
    user_id="US.10000000000000000001", phone="15550001111", name="Sam Stranger"
)


class _Connection:
    """One WhatsApp connection in an organisation of its own, and its webhook."""

    def __init__(
        self,
        harness: Harness,
        graph: FakeGraph,
        client: httpx.AsyncClient,
        tenant_id: str,
        bridge_id: str,
    ) -> None:
        self.harness = harness
        self.graph = graph
        self.client = client
        self.tenant_id = tenant_id
        self.bridge_id = bridge_id

    async def post(self, payload: dict[str, Any]) -> None:
        """Post `payload` as Meta does, signed with the app secret and with
        nothing bound."""
        body = json.dumps(payload).encode()
        with no_tenant():
            response = await self.client.post(
                webhook_path(self.bridge_id),
                content=body,
                headers={SIGNATURE_HEADER: sign(CONFIG["app_secret"], body)},
            )
        assert response.status_code == 200, response.text

    async def deliver(self, wamid: str, payload: dict[str, Any]) -> None:
        """Post a message as Meta does, and return once the bridge has
        handled it."""
        await self.post(payload)

        async def handled() -> bool:
            receipts = await self.scoped(
                select(MessagingEventReceipt).where(
                    MessagingEventReceipt.platform == "whatsapp",
                    MessagingEventReceipt.external_event_id
                    == f"{self.bridge_id}:{wamid}",
                )
            )
            return len(receipts) == 1 and receipts[0].handled_at is not None

        await _eventually(handled, f"WhatsApp message {wamid} to be handled")

    async def say(self, person: _Person, wamid: str, text: str) -> None:
        await self.deliver(
            wamid,
            inbound(
                {"id": wamid, "type": "text", "text": {"body": text}},
                sender=person.phone,
                user_id=person.user_id,
                name=person.name,
            ),
        )

    async def open_chat(self, person: _Person, wamid: str) -> None:
        """The person opening the chat for the first time (`request_welcome`)."""
        await self.deliver(
            wamid,
            inbound(
                {"id": wamid, "type": "request_welcome"},
                sender=person.phone,
                user_id=person.user_id,
                name=person.name,
            ),
        )

    async def scoped(self, query: Any) -> list[Any]:
        return await _scoped(self.harness, self.tenant_id, query)

    async def rooms(self) -> list[Room]:
        return await self.scoped(select(Room).where(Room.bridge_id == self.bridge_id))

    async def account(self, person: _Person) -> ExternalUser | None:
        accounts = await self.scoped(
            select(ExternalUser).where(
                ExternalUser.bridge_id == self.bridge_id,
                ExternalUser.external_user_id == person.user_id,
            )
        )
        return accounts[0] if accounts else None

    def sends_to(self, person: _Person) -> list[dict[str, Any]]:
        return [s for s in self.graph.sends() if s.get("to") == person.phone]


async def _eventually(
    check: Callable[[], Awaitable[bool]], what: str, timeout: float = 15.0
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await check():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


async def _scoped(harness: Harness, tenant_id: str, query: Any) -> list[Any]:
    factory: Any = harness.session_factory
    with tenant_scope(tenant_id):
        async with tenant_session(factory, tenant_id) as session:
            return list((await session.execute(query)).scalars())


async def _bodies(harness: Harness, tenant_id: str) -> list[str]:
    return [
        body
        for body in await _scoped(harness, tenant_id, select(Message.body))
        if body is not None
    ]


async def _organisation(harness: Harness) -> tuple[str, str]:
    """A workspace with one admin, in an organization of its own.

    Each row is written by a session bound to its own id, which is the one
    binding `organizations`' and `tenants`' policies accept. The workspace
    needs its organization: a buddy room's writes check the bound workspace
    belongs to one, as every workspace onboarding creates does.
    """
    factory: Any = harness.session_factory
    tenant_id = str(uuid.uuid4())
    suffix = tenant_id[:8]
    async with factory() as session:
        admin = User(
            name=f"admin-{suffix}", email=f"admin-{suffix}@example.test", role="user"
        )
        session.add(admin)
        await session.commit()
        admin_id = admin.id
    organization_id = str(uuid.uuid4())
    async with organization_session(factory, organization_id) as session:
        session.add(
            Organization(id=organization_id, slug=f"org-{suffix}", name=f"Org {suffix}")
        )
        await session.commit()
    with tenant_scope(tenant_id):
        async with tenant_session(factory, tenant_id) as session:
            session.add(
                Tenant(
                    id=tenant_id,
                    slug=f"ws-{suffix}",
                    name=f"Workspace {suffix}",
                    organization_id=organization_id,
                )
            )
            await session.flush()
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=admin_id, role="admin")
            )
            await session.commit()
    return tenant_id, admin_id


async def _member(harness: Harness, tenant_id: str, name: str) -> str:
    """A Switch user who is a plain member of the organisation."""
    factory: Any = harness.session_factory
    suffix = uuid.uuid4().hex[:8]
    async with factory() as session:
        user = User(name=name, email=f"{name}-{suffix}@example.test", role="user")
        session.add(user)
        await session.commit()
        user_id = user.id
    with tenant_scope(tenant_id):
        async with tenant_session(factory, tenant_id) as session:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user_id, role="member")
            )
            await session.commit()
    return user_id


async def _buddy(harness: Harness, tenant_id: str, owner_id: str, name: str) -> str:
    """`owner_id`'s switch-buddy: an agent registered as theirs, recorded as
    made by a run of the official switch-buddy template, which is the one
    thing that makes an agent a buddy."""
    factory: Any = harness.session_factory
    with tenant_scope(tenant_id):
        registered = await harness.protocol.register_agent(
            name=name,
            description="switch-buddy",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=owner_id,
        )
        async with tenant_session(factory, tenant_id) as session:
            install = TemplateInstall(
                owner_id=owner_id,
                source="official",
                template_id=BUDDY_TEMPLATE_ID,
                template_name="switch-buddy",
                revision=1,
                inputs={},
                builtins={},
            )
            session.add(install)
            await session.flush()
            session.add(
                TemplateInstallResource(
                    install_id=install.id,
                    key=BUDDY_KEY,
                    agent_id=registered.agent_id,
                    fingerprints={},
                )
            )
            await session.commit()
    return registered.agent_id


async def _link_code(wa: _Connection, person: _Person, user_id: str) -> str:
    """The code Switch shows `user_id` for linking `person`'s WhatsApp
    account, as Settings → Messaging apps asks for one."""
    factory: Any = wa.harness.session_factory
    store = ExternalUserStore()
    with tenant_scope(wa.tenant_id):
        async with tenant_session(factory, wa.tenant_id) as session:
            account = await store.get_by_external_id(
                session, wa.bridge_id, person.user_id
            )
            assert account is not None, "the person has not written to Switch yet"
            request = await store.request_link(
                session, account, switch_user_id=user_id, requested_by_user_id=user_id
            )
            code, _expires = await store.issue_link_code(session, request)
            await session.commit()
    return code


async def _linked_with_a_buddy(
    wa: _Connection, session_env: SessionEnv
) -> tuple[str, Room]:
    """Ada linked from the chat, her switch-buddy running, and the room her
    first message made: the buddy's id and the room. Switch's own client runs
    too, as it does in production, since it is what tells a room a message
    never reached WhatsApp."""
    ada_id = await _member(wa.harness, wa.tenant_id, "ada")
    buddy_id = await _buddy(wa.harness, wa.tenant_id, ada_id, "switch-buddy-ada")
    await wa.open_chat(ADA, "wamid.welcome")
    code = await _link_code(wa, ADA, ada_id)
    await wa.say(ADA, "wamid.link", f"!link-account {code}")
    await wa.say(ADA, "wamid.hi", "hi buddy")
    (room,) = await wa.rooms()

    await wire_admin_client(wa.harness, session_env)
    await wa.harness.client_lifecycle.start_all()

    async def running() -> bool:
        return (
            wa.harness.client_lifecycle.get_tenant_agent(buddy_id, wa.tenant_id)
            is not None
        )

    await _eventually(running, "the buddy's client to start")
    buddy = wa.harness.client_lifecycle.get_tenant_agent(buddy_id, wa.tenant_id)
    assert buddy is not None
    await buddy.wait_ready()
    return buddy_id, room


async def _reply(wa: _Connection, buddy_id: str, room: Room, text: str) -> None:
    """The buddy answering in its room, as its session would."""
    with tenant_scope(wa.tenant_id):
        await wa.harness.protocol.send_message(buddy_id, room.id, text)


async def _notices(wa: _Connection, room: Room) -> list[str]:
    """What the room was told about replies that never reached WhatsApp."""
    bodies = await wa.scoped(select(Message.body).where(Message.room_id == room.id))
    return [b for b in bodies if b is not None and "reach WhatsApp" in b]


def _bodies_sent(wa: _Connection, text: str) -> list[dict[str, Any]]:
    return [
        sent
        for sent in wa.sends_to(ADA)
        if text in sent.get("text", {}).get("body", "")
    ]


def _accepting_as(
    wamids: dict[str, str],
) -> Callable[[httpx.Request], httpx.Response]:
    """Meta accepting every message: one whose text carries a key of `wamids`
    as the wamid given for it, anything else as a wamid of its own."""

    def answer(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content).get("text", {}).get("body", "")
        wamid = next(
            (wamid for key, wamid in wamids.items() if key in text),
            f"wamid.{uuid.uuid4().hex}",
        )
        return httpx.Response(200, json={"messages": [{"id": wamid}]})

    return answer


@pytest_asyncio.fixture(loop_scope="session")
async def whatsapp(
    harness: Harness,
    session_env: SessionEnv,
    graph: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Connection]:
    """A WhatsApp connection registered and running in a new organisation."""
    lifecycle = harness.collab_lifecycle
    assert isinstance(lifecycle, CollaborationBridgeLifecycleService)
    # Meta needs a public address to deliver to; without one the adapter
    # refuses to start.
    monkeypatch.setattr(session_env.config, "messaging_public_url", _ORIGIN)
    lifecycle.register_adapter("whatsapp", WhatsAppAdapter, WhatsAppConnectionConfig)
    graph.on("GET", f"{API}/debug_token", token_described())
    graph.on("GET", f"{API}/{PHONE_NUMBER_ID}", phone_number_read)

    tenant_id, _admin_id = await _organisation(harness)
    # This process takes its share of the work, as `main` does at boot, so the
    # bridge registered next is held and listening here.
    await harness.ownership.start()
    with tenant_scope(tenant_id):
        bridge = await lifecycle.register(
            bridge_type="whatsapp",
            display_name="WhatsApp",
            connection_config=dict(CONFIG),
            channel_creation_enabled=False,
            preconfigured=False,
        )
    assert lifecycle.holds(bridge.id)

    async def connected() -> bool:
        return lifecycle.is_connected(bridge.id)

    await _eventually(connected, "the WhatsApp bridge to connect")

    app = FastAPI()
    app.include_router(
        create_bridge_webhook_router(
            BridgeWebhookService(
                lifecycle=lifecycle,
                session_factory=harness.session_factory,  # type: ignore[arg-type]
                receipts=MessagingEventReceiptStore(),
            )
        )
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN)
    try:
        yield _Connection(harness, graph, client, tenant_id, bridge.id)
    finally:
        await client.aclose()


async def test_a_stranger_is_told_once_how_to_link_and_gets_no_room(
    whatsapp: _Connection,
) -> None:
    wa = whatsapp

    await wa.say(STRANGER, "wamid.stranger1", "hello from a stranger")

    (notice,) = wa.graph.sends()
    assert notice["to"] == STRANGER.phone
    assert "recipient" not in notice
    assert notice["context"] == {"message_id": "wamid.stranger1"}
    assert (
        "WhatsApp account isn't linked to a Switch account" in (notice["text"]["body"])
    )
    assert await wa.rooms() == []
    account = await wa.account(STRANGER)
    assert account is not None
    assert STRANGER.phone not in account.external_username

    # Within the notice's window a second message is told nothing more, and
    # still makes no room.
    await wa.say(STRANGER, "wamid.stranger2", "still nobody answering?")

    assert len(wa.graph.sends()) == 1
    assert await wa.rooms() == []
    for tenant in (wa.tenant_id, TENANT_ZERO_ID):
        bodies = await _bodies(wa.harness, tenant)
        assert "hello from a stranger" not in bodies
        assert "still nobody answering?" not in bodies
    assert wa.graph.receipts() == []


async def test_a_username_that_is_an_agents_name_is_not_taken_for_its_echo(
    whatsapp: _Connection,
) -> None:
    """A WhatsApp username is the person's whole handle, so it can be an
    agent's name. No agent posts in a chat with the number, so nothing there
    is an agent's message coming back."""
    wa = whatsapp
    owner_id = await _member(wa.harness, wa.tenant_id, "owner")
    await _buddy(wa.harness, wa.tenant_id, owner_id, "helper-bot")
    payload = inbound(
        {"id": "wamid.named", "type": "text", "text": {"body": "hello"}},
        sender=STRANGER.phone,
        user_id=STRANGER.user_id,
        name=STRANGER.name,
    )
    payload["entry"][0]["changes"][0]["value"]["contacts"][0]["profile"]["username"] = (
        "@helper-bot"
    )

    await wa.deliver("wamid.named", payload)

    (notice,) = wa.sends_to(STRANGER)
    assert "isn't linked to a Switch account" in notice["text"]["body"]


async def test_a_strangers_command_gets_the_lobby_hello_and_no_room(
    whatsapp: _Connection,
) -> None:
    wa = whatsapp

    await wa.say(STRANGER, "wamid.cmd1", "!invite-agent reviewer")
    await wa.say(STRANGER, "wamid.cmd2", "!list-agents")

    # A command is answered every time, since it was run on purpose.
    first, second = wa.sends_to(STRANGER)
    assert len(wa.graph.sends()) == 2
    assert first["context"] == {"message_id": "wamid.cmd1"}
    assert second["context"] == {"message_id": "wamid.cmd2"}
    for hello in (first, second):
        body = hello["text"]["body"]
        assert "switch-buddy answers" in body
        assert "If this WhatsApp account isn't linked to your Switch account" in body
    assert await wa.rooms() == []
    assert await wa.account(STRANGER) is not None
    assert wa.graph.receipts() == []


async def test_a_linked_person_with_a_buddy_gets_a_room_with_only_the_buddy(
    whatsapp: _Connection,
) -> None:
    wa = whatsapp
    ada_id = await _member(wa.harness, wa.tenant_id, "ada")
    buddy_id = await _buddy(wa.harness, wa.tenant_id, ada_id, "switch-buddy-ada")

    # Opening the chat is answered with the hello, and is how Switch first
    # comes to know her: WhatsApp has no directory to find her in.
    await wa.open_chat(ADA, "wamid.welcome")

    (hello,) = wa.sends_to(ADA)
    assert "switch-buddy answers" in hello["text"]["body"]
    assert await wa.rooms() == []

    # She links the account from the chat with the code Switch showed her.
    code = await _link_code(wa, ADA, ada_id)
    await wa.say(ADA, "wamid.link", f"!link-account {code}")

    _hello, linked = wa.sends_to(ADA)
    assert "Linked this WhatsApp account" in linked["text"]["body"]
    account = await wa.account(ADA)
    assert account is not None
    (claim,) = await wa.scoped(
        select(ExternalUserClaim).where(
            ExternalUserClaim.external_user_id == account.id
        )
    )
    assert (claim.user_id, claim.verified_at is not None) == (ada_id, True)
    assert await wa.rooms() == []

    await wa.say(ADA, "wamid.hi", "hi buddy")

    (room,) = await wa.rooms()
    assert room.external_channel_id == ADA.user_id
    assert room.channel_type == "direct"
    assert room.owner_id == ada_id
    factory: Any = wa.harness.session_factory
    with tenant_scope(wa.tenant_id):
        async with tenant_session(factory, wa.tenant_id) as session:
            assert await RoomStore().get_agent_ids(session, room.id) == [buddy_id]

    async def in_the_room() -> bool:
        bodies = await wa.scoped(select(Message.body).where(Message.room_id == room.id))
        return "hi buddy" in bodies

    await _eventually(in_the_room, "her message to land in the buddy's room")
    # She is no stranger now: nothing answering her message tells her to link.
    assert not any(
        "isn't linked" in sent["text"]["body"]
        for sent in wa.sends_to(ADA)
        if sent.get("context") == {"message_id": "wamid.hi"}
    )
    assert wa.graph.receipts() == []


async def test_what_whatsapp_will_not_carry_is_told_in_the_room_once(
    whatsapp: _Connection, session_env: SessionEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    wa = whatsapp
    buddy_id, room = await _linked_with_a_buddy(wa, session_env)
    messages = f"{API}/{PHONE_NUMBER_ID}/messages"

    def told(count: int) -> Callable[[], Awaitable[bool]]:
        async def check() -> bool:
            return len(await _notices(wa, room)) == count

        return check

    def sent(text: str) -> Callable[[], Awaitable[bool]]:
        async def check() -> bool:
            return bool(_bodies_sent(wa, text))

        return check

    # The window has closed: the room is told, and nothing stands in for the
    # reply in a chat that takes nothing.
    wa.graph.on("POST", messages, refusing(400, 131047))
    await _reply(wa, buddy_id, room, "first reply")
    await _eventually(told(1), "the room to be told the reply was refused")
    (refused,) = await _notices(wa, room)
    assert "switch-buddy-ada's message didn't reach WhatsApp" in refused
    assert WINDOW_CLOSED in refused

    # A second refusal tells the room nothing more. The room's messages go
    # out in order, so once the third reply is sent the second has settled.
    await _reply(wa, buddy_id, room, "second reply")
    await _eventually(sent("second reply"), "the second reply to be tried")
    wa.graph.on("POST", messages, answers(OK))
    await _reply(wa, buddy_id, room, "third reply")
    await _eventually(sent("third reply"), "the third reply to be sent")
    assert len(await _notices(wa, room)) == 1

    # A reply WhatsApp took and failed later is told once, however often
    # Meta repeats the status.
    await wa.post(failed_status("wamid.ok1", 131026))
    await _eventually(told(2), "the room to be told it failed after all")
    await wa.post(failed_status("wamid.ok1", 131026))
    later = (await _notices(wa, room))[-1]
    assert "didn't reach WhatsApp after all" in later
    assert "couldn't deliver it to this person" in later

    # An account rate limit only delays a reply: it is sent again after the
    # wait, and the room is told nothing.
    monkeypatch.setattr(
        whatsapp_adapter,
        "_SEND_AGAIN_AFTER",
        {**whatsapp_adapter._SEND_AGAIN_AFTER, "defer": 0.2},
    )
    wa.graph.on(
        "POST", messages, answers(refusing(400, 80007, "Rate limit hit"), "late")
    )
    await _reply(wa, buddy_id, room, "fourth reply")

    async def delivered_late() -> bool:
        return len(_bodies_sent(wa, "fourth reply")) == 2

    await _eventually(delivered_late, "the fourth reply to be sent after the wait")
    assert len(await _notices(wa, room)) == 2

    # In a chat that refuses every reply only after taking it, as WhatsApp
    # does once its window closes, the room is told once rather than about
    # every reply, until the person writes again.
    def refusals_settled(count: int) -> Callable[[], Awaitable[bool]]:
        async def check() -> bool:
            receipts = await wa.scoped(
                select(MessagingEventReceipt).where(
                    MessagingEventReceipt.external_event_id.startswith(
                        f"{wa.bridge_id}\x1fpost_refused\x1f"
                    )
                )
            )
            return len(receipts) == count and all(
                r.handled_at is not None for r in receipts
            )

        return check

    wa.graph.on("POST", messages, _accepting_as({"fifth reply": "wamid.fifth"}))
    await _reply(wa, buddy_id, room, "fifth reply")
    await _eventually(sent("fifth reply"), "the fifth reply to be sent")
    await wa.post(failed_status("wamid.fifth", 131026))
    await _eventually(refusals_settled(2), "the fifth reply's refusal to settle")
    assert len(await _notices(wa, room)) == 2

    await wa.say(ADA, "wamid.back", "still there?")
    wa.graph.on("POST", messages, _accepting_as({"sixth reply": "wamid.sixth"}))
    await _reply(wa, buddy_id, room, "sixth reply")
    await _eventually(sent("sixth reply"), "the sixth reply to be sent")
    await wa.post(failed_status("wamid.sixth", 131026))
    await _eventually(told(3), "the room to be told again after Ada wrote")
