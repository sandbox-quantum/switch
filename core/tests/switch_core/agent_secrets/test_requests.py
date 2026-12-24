"""An agent asks its owner for a secret, and the owner answers, against Postgres.

The room is told only that the agent asked; the name and purpose reach the
owner alone. The answer reaches the agent as a notice addressed to it,
naming the request id only. Core seals a value typed outside Console
(`grant_from_value`) and keeps none of it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_secrets.requests import (
    ask_request,
    take_request,
    take_request_for,
)
from switch_core.agent_secrets.sealing import grant_from_value
from switch_core.bridges.agent.operations import agent_secrets as secret_ops
from switch_core.bridges.agent.operations import context as op_context
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    SECRET_REQUEST_FOR_KEY,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
    AdminMessageType,
    admin_extra_content,
    notice_addressed_to,
)
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSecret,
    AgentSecretGrant,
    AgentSessionActivityItem,
    AuditEvent,
    PendingAgentRequest,
    Room,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.feature_flags import AGENT_SECRETS
from switch_core.gateway.agent_secrets import router as agent_secrets_router
from tests.switch_core.agent_secrets.test_sealing import _open
from tests.switch_core.connections.fake_vendor import FakeVendor
from tests.switch_core.connections.service_harness import (
    BEFORE_SPLIT_CATALOG,
    build_service_harness,
)
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    add_room,
    cookies_for,
    enroll_console,
    place_agent,
)

NAME = "EXAMPLE_API_KEY"
PURPOSE = "to call the example API for the weekly report"
VALUE = "example-secret-value"
ASKED = "asked its owner for a secret. Only ada can answer, in Switch Console or the dashboard."


@dataclass
class Notice:
    transport_room_id: str
    body: str
    message_type: AdminMessageType
    extra: dict[str, object]
    thread_root_id: str | None = None

    @property
    def content(self) -> dict[str, object]:
        return {**self.extra, **admin_extra_content(self.message_type)}


@dataclass
class World:
    harness: Harness
    client: httpx.AsyncClient
    owner: User
    controller: EnrolledController
    keys: dict[str, str]
    agent_id: str
    room_id: str
    transport_room_id: str
    notices: list[Notice] = field(default_factory=list)

    async def ask(self, *, in_room: bool = False, **overrides: Any) -> httpx.Response:
        """`in_room`: as the agent's session in the room, as its controller
        names it, so its turn there is what asked."""
        room = {"X-Switch-Room-Id": self.room_id} if in_room else {}
        return await self.client.post(
            f"/agents/{self.agent_id}/ops/request_secret",
            json={"name": NAME, "purpose": PURPOSE, **overrides},
            headers={**self.controller.headers, **room},
        )

    async def turn(self, *, message_id: str, thread_id: str) -> None:
        """The agent's turn under way in the room, started by `message_id`."""
        async with tenant_session(self.harness.session_factory, TENANT_ZERO_ID) as s:
            s.add(
                AgentSessionActivityItem(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=self.agent_id,
                    session_id="s-1",
                    turn_id="turn-1",
                    item_id="turn",
                    kind="turn",
                    revision=1,
                    status="running",
                    title="",
                    text="",
                    room_id=self.room_id,
                    thread_id=thread_id,
                    message_id=message_id,
                    occurred_at=datetime.now(UTC),
                )
            )
            await s.commit()

    async def requests(self, user: User) -> list[dict[str, Any]]:
        response = await self.client.get(
            "/gateway/agent-secrets/requests", cookies=cookies_for(user)
        )
        assert response.status_code == 200, response.text
        return list(response.json()["requests"])

    async def secret(self, name: str = NAME) -> dict[str, Any]:
        created = await self.client.post(
            "/gateway/agent-secrets",
            json={"name": name, "note": "", "expires_at": "2030-01-01T00:00:00Z"},
            cookies=cookies_for(self.owner),
        )
        assert created.status_code == 201, created.text
        return dict(created.json()["secret"])


def _keypair() -> dict[str, str]:
    private = X25519PrivateKey.generate()
    return {
        "publicKey": base64.b64encode(
            private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode(),
        "privateKey": base64.b64encode(
            private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        ).decode(),
    }


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_service_harness(
        session_factory,
        FakeVendor(),
        workspace_gate=False,
        catalog=BEFORE_SPLIT_CATALOG,
    )[0]
    harness.gateway_app.include_router(agent_secrets_router)
    harness.protocol.config.feature_flags = {AGENT_SECRETS: True}
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def world(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    async with harness.client() as client:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        keys = _keypair()
        registered = await client.patch(
            f"/v1/management/controllers/{controller.controller_id}",
            json={"public_key": {"alg": "X25519", "key": keys["publicKey"]}},
            headers=controller.headers,
        )
        assert registered.status_code == 200, registered.text
        agent_id = await place_agent(client, controller, name="builder")
        room_id = await add_room(harness.session_factory, agent_id, name="desk")
        async with harness.session_factory() as session:
            room = await session.get(Room, room_id)
            assert room is not None
            transport_room_id = room.transport_room_id
        world = World(
            harness,
            client,
            owner,
            controller,
            keys,
            agent_id,
            room_id,
            transport_room_id,
        )

        async def connected() -> str:
            return room_id

        monkeypatch.setattr(secret_ops, "require_connected_room", connected)
        admin = object.__new__(SystemActor)

        async def send_admin(
            transport_room_id: str,
            body: str,
            *,
            message_type: AdminMessageType,
            thread_root_id: str | None,
            extra_content: dict[str, object],
        ) -> str:
            world.notices.append(
                Notice(
                    transport_room_id,
                    body,
                    message_type,
                    extra_content,
                    thread_root_id,
                )
            )
            return "$posted"

        admin.send_admin = send_admin  # type: ignore[method-assign]
        harness.protocol.client_lifecycle.get_by_type = (  # type: ignore[attr-defined]
            lambda client_type, _tenant: [admin] if client_type == "admin" else []
        )
        yield world


async def _audit(harness: Harness, action: AuditAction) -> list[AuditEvent]:
    async with harness.session_factory() as session:
        return list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.action == action.value)
            )
        )


async def _waiting(harness: Harness) -> list[PendingAgentRequest]:
    async with harness.session_factory() as session:
        return list(
            await session.scalars(
                select(PendingAgentRequest).where(PendingAgentRequest.kind == "secret")
            )
        )


class TestRequestSecret:
    async def test_the_room_is_told_only_that_the_agent_asked(
        self, world: World
    ) -> None:
        response = await world.ask()

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result["status"] == "pending" and result["request_id"]
        assert "fill in the request's form" in result["tell_owner"]
        assert "not to paste" in result["tell_owner"]
        [notice] = world.notices
        state = notice.extra[SECRET_REQUEST_STATE_KEY]
        assert isinstance(state, dict)
        assert state["expires_at"]
        assert state == {
            "request_id": result["request_id"],
            "agent_id": world.agent_id,
            "state": "asked",
            "expires_at": state["expires_at"],
        }
        assert notice.transport_room_id == world.transport_room_id
        assert notice.body.endswith(ASKED) and "builder" in notice.body
        assert NAME not in notice.body and "weekly report" not in notice.body
        assert notice_addressed_to(notice.content) is None
        [event] = await _audit(world.harness, AuditAction.AGENT_SECRET_REQUESTED)
        assert event.details is not None
        assert event.details["name"] == NAME
        assert event.details["purpose"] == PURPOSE
        assert event.details["request_id"] == result["request_id"]

    async def test_asked_from_a_thread_it_is_told_and_answered_in_that_thread(
        self, world: World
    ) -> None:
        await world.turn(message_id="$reply", thread_id="$asked")

        request_id = (await world.ask(in_room=True)).json()["result"]["request_id"]
        declined = await world.client.post(
            f"/gateway/agent-secrets/requests/{request_id}/decline",
            cookies=cookies_for(world.owner),
        )

        assert declined.status_code == 200, declined.text
        asked, told = world.notices
        assert (asked.thread_root_id, told.thread_root_id) == ("$asked", "$asked")
        assert notice_addressed_to(told.content) == world.agent_id

    async def test_asked_at_the_root_it_is_answered_under_its_notice(
        self, world: World
    ) -> None:
        request_id = (await world.ask(in_room=True)).json()["result"]["request_id"]
        await world.client.post(
            f"/gateway/agent-secrets/requests/{request_id}/decline",
            cookies=cookies_for(world.owner),
        )

        asked, told = world.notices
        assert (asked.thread_root_id, told.thread_root_id) == (None, "$posted")

    async def test_asking_again_returns_the_waiting_request(self, world: World) -> None:
        first = (await world.ask()).json()["result"]
        again = (await world.ask(name=NAME.lower())).json()["result"]

        assert again == first
        assert len(world.notices) == 1
        assert len(await _waiting(world.harness)) == 1

    async def test_a_secret_already_held_is_reported_granted(
        self, world: World
    ) -> None:
        secret = await world.secret()
        async with tenant_session(world.harness.session_factory, TENANT_ZERO_ID) as s:
            await grant_from_value(
                s,
                world.harness.protocol.client_lifecycle,
                owner=world.owner,
                agent=await _agent(s, world.agent_id),
                secret=await _secret(s, secret["id"]),
                delivery="file",
                value=VALUE,
            )

        response = await world.ask()

        assert response.json()["result"] == {
            "status": "granted",
            "name": NAME,
            "delivery": "file",
        }
        assert world.notices == []

    @pytest.mark.parametrize(
        ("overrides", "problem"),
        [
            ({"name": "SWITCH_TOKEN"}, "reserved for Switch"),
            ({"name": "1BAD"}, "not a variable name"),
            ({"purpose": "  "}, "purpose"),
        ],
    )
    async def test_a_bad_request_asks_nothing(
        self, world: World, overrides: dict[str, str], problem: str
    ) -> None:
        response = await world.ask(**overrides)

        assert response.status_code == 400
        assert problem in response.json()["detail"]
        assert world.notices == []
        assert await _waiting(world.harness) == []


class TestOwnerAnswers:
    async def test_only_the_owner_sees_and_declines_a_request(
        self, world: World
    ) -> None:
        request_id = (await world.ask()).json()["result"]["request_id"]
        other = await add_member(world.harness.session_factory, "bob")

        [listed] = await world.requests(world.owner)
        assert listed["request_id"] == request_id
        assert listed["agent_id"] == world.agent_id
        assert (listed["name"], listed["purpose"]) == (NAME, PURPOSE)
        assert listed["requested_at"]
        assert await world.requests(other) == []
        refused = await world.client.post(
            f"/gateway/agent-secrets/requests/{request_id}/decline",
            cookies=cookies_for(other),
        )
        assert refused.status_code == 404

        declined = await world.client.post(
            f"/gateway/agent-secrets/requests/{request_id}/decline",
            cookies=cookies_for(world.owner),
        )

        assert declined.status_code == 200, declined.text
        assert declined.json() == {"agent_told": True}
        assert await world.requests(world.owner) == []
        told = world.notices[-1]
        assert told.body == (
            f"Your secret request {request_id} was declined; call list_my_secrets."
        )
        assert notice_addressed_to(told.content) == world.agent_id
        assert told.extra[SECRET_REQUEST_FOR_KEY] == world.agent_id
        assert told.extra[SECRET_REQUEST_STATE_KEY] == {
            "request_id": request_id,
            "agent_id": world.agent_id,
            "state": "declined",
            "brief": "ada declined the secret builder asked for.",
        }
        [event] = await _audit(world.harness, AuditAction.AGENT_SECRET_DECLINED)
        assert event.actor_user_id == world.owner.id

    async def test_a_grant_answers_the_request_and_tells_the_agent(
        self, world: World
    ) -> None:
        request_id = (await world.ask()).json()["result"]["request_id"]
        secret = await world.secret()
        sealed = None
        async with tenant_session(world.harness.session_factory, TENANT_ZERO_ID) as s:
            answered = await grant_from_value(
                s,
                world.harness.protocol.client_lifecycle,
                owner=world.owner,
                agent=await _agent(s, world.agent_id),
                secret=await _secret(s, secret["id"]),
                delivery="env",
                value=VALUE,
            )
            grant = await s.scalar(select(AgentSecretGrant))
            assert grant is not None
            sealed = grant.sealed
            scope = grant.scope

        assert answered["answered_request"] == {
            "request_id": request_id,
            "agent_told": True,
        }
        assert await world.requests(world.owner) == []
        told = world.notices[-1]
        assert told.body.startswith(
            f"Your secret request {request_id} was granted; call list_my_secrets."
        )
        assert "$SWITCH_SECRETS_DIR/<NAME>" in told.body
        assert notice_addressed_to(told.content) == world.agent_id
        assert told.extra[SECRET_REQUEST_STATE_KEY] == {
            "request_id": request_id,
            "agent_id": world.agent_id,
            "state": "granted",
            "brief": "ada gave the secret builder asked for.",
        }
        assert scope["controllerId"] == world.controller.controller_id
        assert scope["expiresAt"] == secret["expires_at"]
        assert _open(world.keys, scope, sealed) == VALUE

    async def test_a_value_sealed_on_core_is_never_logged_or_stored(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        await world.ask()
        secret = await world.secret()
        async with tenant_session(world.harness.session_factory, TENANT_ZERO_ID) as s:
            await grant_from_value(
                s,
                world.harness.protocol.client_lifecycle,
                owner=world.owner,
                agent=await _agent(s, world.agent_id),
                secret=await _secret(s, secret["id"]),
                delivery="env",
                value=VALUE,
            )

        assert VALUE not in caplog.text
        async with world.harness.session_factory() as session:
            rows: list[Any] = [
                *await session.scalars(select(AgentSecretGrant)),
                *await session.scalars(select(AgentSecret)),
                *await session.scalars(select(AuditEvent)),
                *await session.scalars(select(PendingAgentRequest)),
            ]
        stored = json.dumps(
            [
                {
                    column: str(getattr(row, column))
                    for column in row.__mapper__.c.keys()
                }
                for row in rows
            ]
        )
        assert VALUE not in stored
        assert all(VALUE not in notice.body for notice in world.notices)


async def _agent(session: AsyncSession, agent_id: str) -> Agent:
    agent = await session.get(Agent, agent_id)
    assert agent is not None
    return agent


async def _secret(session: AsyncSession, secret_id: str) -> AgentSecret:
    secret = await session.scalar(
        select(AgentSecret).where(AgentSecret.id == secret_id)
    )
    assert secret is not None
    return secret


async def _transfer(world: World, to: User) -> None:
    async with world.harness.session_factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == world.agent_id).values(owner_id=to.id)
        )
        await session.commit()


async def _decline(world: World, user: User, request_id: str) -> httpx.Response:
    return await world.client.post(
        f"/gateway/agent-secrets/requests/{request_id}/decline",
        cookies=cookies_for(user),
    )


class TestOwnerBinding:
    async def test_a_transferred_agents_request_reaches_neither_owner(
        self, world: World
    ) -> None:
        request_id = (await world.ask()).json()["result"]["request_id"]
        bob = await add_member(world.harness.session_factory, "bob")
        await _transfer(world, bob)

        assert await world.requests(bob) == []
        assert await world.requests(world.owner) == []
        assert (await _decline(world, bob, request_id)).status_code == 404
        assert (await _decline(world, world.owner, request_id)).status_code == 404
        async with tenant_session(world.harness.session_factory, TENANT_ZERO_ID) as s:
            assert await take_request_for(s, world.agent_id, NAME, bob.id) is None
        assert len(world.notices) == 1

    async def test_asking_again_after_a_transfer_asks_the_new_owner(
        self, world: World
    ) -> None:
        first = (await world.ask()).json()["result"]["request_id"]
        bob = await add_member(world.harness.session_factory, "bob")
        await _transfer(world, bob)

        again = (await world.ask()).json()["result"]["request_id"]

        assert again != first
        assert world.notices[-1].body.endswith(
            "asked its owner for a secret. Only bob can answer, in Switch Console or the dashboard."
        )
        [listed] = await world.requests(bob)
        assert listed["request_id"] == again
        assert len(await _waiting(world.harness)) == 1


class TestConcurrency:
    async def test_two_asks_at_once_from_two_rooms_make_one_request(
        self, world: World
    ) -> None:
        other_room = await add_room(
            world.harness.session_factory, world.agent_id, name="other"
        )
        factory = world.harness.session_factory

        async with tenant_session(factory, TENANT_ZERO_ID) as first:
            made, created = await ask_request(
                first,
                room_id=world.room_id,
                agent_id=world.agent_id,
                owner_id=world.owner.id,
                name=NAME,
                purpose=PURPOSE,
            )
            assert created

            async def second_ask() -> tuple[Any, bool]:
                async with tenant_session(factory, TENANT_ZERO_ID) as second:
                    result = await ask_request(
                        second,
                        room_id=other_room,
                        agent_id=world.agent_id,
                        owner_id=world.owner.id,
                        name=NAME.lower(),
                        purpose=PURPOSE,
                    )
                    await second.commit()
                    return result

            racing = asyncio.create_task(second_ask())
            await asyncio.sleep(0.3)
            assert not racing.done()
            await first.commit()
        found, told_here = await racing

        assert told_here
        assert found.request_id == made.request_id
        assert [row.room_id for row in await _waiting(world.harness)] == [other_room]

    async def test_asking_again_in_another_room_moves_the_request_there(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = (await world.ask()).json()["result"]
        other_room = await add_room(
            world.harness.session_factory, world.agent_id, name="other"
        )
        async with world.harness.session_factory() as session:
            other = await session.get(Room, other_room)
            assert other is not None
            other_transport = other.transport_room_id

        async def connected() -> str:
            return other_room

        monkeypatch.setattr(secret_ops, "require_connected_room", connected)
        again = (await world.ask()).json()["result"]
        once_more = (await world.ask()).json()["result"]

        assert again["request_id"] == once_more["request_id"] == first["request_id"]
        assert [n.transport_room_id for n in world.notices] == [
            world.transport_room_id,
            other_transport,
        ]
        assert world.notices[-1].extra[SECRET_REQUEST_KEY] == first["request_id"]
        assert [row.room_id for row in await _waiting(world.harness)] == [other_room]
        assert len(await _audit(world.harness, AuditAction.AGENT_SECRET_REQUESTED)) == 2

        declined = await world.client.post(
            f"/gateway/agent-secrets/requests/{first['request_id']}/decline",
            cookies=cookies_for(world.owner),
        )
        assert declined.status_code == 200, declined.text
        assert world.notices[-1].transport_room_id == other_transport

    async def test_two_asks_at_once_from_another_room_move_it_once(
        self, world: World
    ) -> None:
        factory = world.harness.session_factory
        async with tenant_session(factory, TENANT_ZERO_ID) as session:
            made, _ = await ask_request(
                session,
                room_id=world.room_id,
                agent_id=world.agent_id,
                owner_id=world.owner.id,
                name=NAME,
                purpose=PURPOSE,
            )
            await session.commit()
        other_room = await add_room(factory, world.agent_id, name="other")

        async def ask_there() -> tuple[Any, bool]:
            async with tenant_session(factory, TENANT_ZERO_ID) as session:
                result = await ask_request(
                    session,
                    room_id=other_room,
                    agent_id=world.agent_id,
                    owner_id=world.owner.id,
                    name=NAME,
                    purpose=PURPOSE,
                )
                await asyncio.sleep(0.2)
                await session.commit()
                return result

        results = await asyncio.gather(ask_there(), ask_there())

        assert {request.request_id for request, _ in results} == {made.request_id}
        assert sorted(told for _, told in results) == [False, True]
        assert [row.room_id for row in await _waiting(world.harness)] == [other_room]

    async def test_a_decline_and_a_grant_at_once_answer_once(
        self, world: World
    ) -> None:
        request_id = (await world.ask()).json()["result"]["request_id"]
        factory = world.harness.session_factory

        async with tenant_session(factory, TENANT_ZERO_ID) as declining:
            declined = await take_request(declining, request_id, world.owner.id)
            assert declined is not None

            async def grant_takes() -> Any:
                async with tenant_session(factory, TENANT_ZERO_ID) as granting:
                    return await take_request_for(
                        granting, world.agent_id, NAME, world.owner.id
                    )

            racing = asyncio.create_task(grant_takes())
            await asyncio.sleep(0.3)
            assert not racing.done()
            await declining.commit()
        assert await racing is None

    async def test_racing_answers_through_the_routes_tell_the_agent_once(
        self, world: World
    ) -> None:
        request_id = (await world.ask()).json()["result"]["request_id"]
        secret = await world.secret()

        async def grant() -> dict[str, Any]:
            async with tenant_session(
                world.harness.session_factory, TENANT_ZERO_ID
            ) as s:
                return await grant_from_value(
                    s,
                    world.harness.protocol.client_lifecycle,
                    owner=world.owner,
                    agent=await _agent(s, world.agent_id),
                    secret=await _secret(s, secret["id"]),
                    delivery="env",
                    value=VALUE,
                )

        declined, granted = await asyncio.gather(
            _decline(world, world.owner, request_id), grant()
        )

        answers = [n for n in world.notices if notice_addressed_to(n.content)]
        assert len(answers) == 1
        assert (declined.status_code == 200) != (
            granted["answered_request"] is not None
        )
        if declined.status_code != 200:
            assert "already answered" in declined.json()["detail"]
