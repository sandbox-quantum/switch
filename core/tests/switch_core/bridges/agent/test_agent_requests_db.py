"""Postgres-backed multi-pod tests for AgentRequests and apply_change_request.

Two separate `AgentRequests(session_factory=...)` instances share only the
database, mirroring two switch-core pods handling the hold and confirm turns.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.agent_change_requests import (
    _serialize_managed_changes,
    _serialize_new_agent,
    apply_change_request,
)
from switch_core.bridges.agent.operations import agent_management as agent_mgmt_ops
from switch_core.bridges.agent.protocol.agent_management import (
    ManagedAgentChanges,
    NewManagedAgent,
)
from switch_core.clients.agent_admin import (
    AgentRequests,
    ChangeAlreadyWaiting,
    ChangeRequest,
    HeldChange,
    OutdatedChangeRequest,
)
from switch_core.connections.broker import CONNECTOR_REVOKED, ServiceError
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    PendingAgentRequest,
    Room,
    User,
)
from switch_core.db.stores.agent_store import AgentStore


async def _seed_room(
    session_factory: async_sessionmaker[AsyncSession], room_id: str = "room-1"
) -> str:
    async with session_factory() as session:
        session.add(
            Room(
                id=room_id,
                transport_room_id=f"!{room_id}:local",
                name="Test room",
                description="Test room",
            )
        )
        await session.commit()
    return room_id


async def _seed_owner_and_agent(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_id: str = "user-alex",
    agent_id: str = "agent-target-1",
    agent_name: str = "stay-on-track",
    known_agent_type: str | None = "claude-code",
) -> tuple[User, Agent]:
    async with session_factory() as session:
        owner = await session.get(User, owner_id)
        if owner is None:
            owner = User(
                id=owner_id,
                name="Alex Rivera",
                email=f"{owner_id}@example.test",
                role="user",
            )
            session.add(owner)
            await session.flush()
        client = Client(
            id=f"client-{agent_id}",
            type="agent",
            transport_user_id=f"@{agent_id}:local",
            display_name=agent_name,
        )
        session.add(client)
        api_key = ApiKey(
            id=f"key-{agent_id}",
            user_id=owner.id,
            key_hash=f"hash-{agent_id}",
            encrypted_key=f"enc-{agent_id}",
            label=f"key-{agent_id}",
            type="agent",
        )
        session.add(api_key)
        await session.flush()
        metadata: dict[str, Any] = {}
        if known_agent_type is not None:
            metadata["known_agent_type"] = known_agent_type
        agent = Agent(
            id=agent_id,
            name=agent_name,
            description="Daily tracker",
            agent_type="assistant",
            connector_type="mcp",
            integration_profile={},
            client_id=client.id,
            api_key_id=api_key.id,
            owner_id=owner.id,
            metadata_=metadata,
        )
        session.add(agent)
        await session.commit()
    return owner, agent


def _sample_change(
    *,
    agent_name: str = "stay-on-track",
    service: str = "github",
    requested_by: str = "switch-buddy",
    owner_id: str = "user-alex",
    agent_id: str = "agent-target-1",
) -> ChangeRequest:
    return ChangeRequest(
        requested_by_id="agent-buddy-1",
        requested_by=requested_by,
        requested_by_label=requested_by,
        owner_id=owner_id,
        owner_name="Alex Rivera",
        agent_name=agent_name,
        agent_id=agent_id,
        asks_to=f"give **{agent_name}** access to a service",
        before={},
        fields=("service",),
        summary=(
            f"use Alex Rivera's `{service}` connection, access `read`",
            "reaching `repositories: acme/app, acme/docs`",
        ),
        action={
            "kind": "service_grant",
            "tenant_id": TENANT_ZERO_ID,
            "agent_id": agent_id,
            "service": service,
            "access": "read",
            "resources": {"repositories": ["acme/app", "acme/docs"]},
        },
    )


async def test_hold_read_and_atomic_take_across_two_instances(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = _sample_change()

    await pod_a.hold_change_async(room_id, req)

    # Second pod sees the held request (case-insensitive on agent name).
    waiting = await pod_b.waiting_change_async(room_id, req.agent_name.upper())
    assert waiting is not None
    assert waiting.to_payload() == req.to_payload()

    # Second pod claims it atomically; first pod can no longer claim it.
    taken = await pod_b.take_change_async(room_id, req.agent_name)
    assert taken is not None
    assert taken.to_payload() == req.to_payload()
    assert await pod_a.take_change_async(room_id, req.agent_name) is None
    assert await pod_b.waiting_change_async(room_id, req.agent_name) is None


async def test_the_notice_is_noted_for_its_own_request_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Noting the notice is seen on another instance, a stale nonce notes
    nothing, and the request as held still matches the one taken."""
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-1")
    await pod_a.hold_change_async(room_id, req)

    await pod_a.note_notice_async(room_id, req.agent_name, "n-0", "$stale")
    unnoted = await pod_b.waiting_change_async(room_id, req.agent_name)
    assert unnoted is not None and unnoted.notice_event_id is None

    await pod_a.note_notice_async(room_id, req.agent_name.upper(), "n-1", "$notice")

    waiting = await pod_b.waiting_change_async(room_id, req.agent_name)
    assert waiting is not None
    assert waiting.notice_event_id == "$notice"
    assert waiting.to_payload() == replace(req, notice_event_id="$notice").to_payload()
    taken = await pod_b.take_change_async(room_id, req.agent_name)
    assert taken == waiting


async def test_a_take_for_another_nonce_leaves_the_waiting_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-2")
    await pod_a.hold_change_async(room_id, req)

    assert await pod_b.take_change_async(room_id, req.agent_name, nonce="n-1") is None
    assert await pod_a.waiting_change_async(room_id, req.agent_name) is not None
    taken = await pod_b.take_change_async(room_id, req.agent_name, nonce="n-2")
    assert taken is not None and taken.nonce == "n-2"


async def test_duplicate_hold_across_instances_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    await pod_a.hold_change_async(room_id, first)
    with pytest.raises(ChangeAlreadyWaiting) as exc_info:
        await pod_b.hold_change_async(room_id, second)

    assert exc_info.value.waiting.to_payload() == first.to_payload()


async def test_expired_change_is_hidden_and_replaceable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    await pod_a.hold_change_async(room_id, first)
    async with session_factory() as session:
        await session.execute(
            update(PendingAgentRequest)
            .where(PendingAgentRequest.room_id == room_id)
            .values(expires_at=func.now() - timedelta(seconds=5))
        )
        await session.commit()

    assert await pod_b.waiting_change_async(room_id, first.agent_name) is None
    assert await pod_b.take_change_async(room_id, first.agent_name) is None

    # A fresh hold replaces the lapsed row cleanly, and says which it replaced.
    held = await pod_b.hold_change_async(room_id, second)
    assert held.replaced is not None
    assert held.replaced.to_payload() == first.to_payload()
    waiting = await pod_a.waiting_change_async(room_id, second.agent_name)
    assert waiting is not None
    assert waiting.to_payload() == second.to_payload()


async def test_deletion_request_shared_across_instances_and_claimed_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)

    await pod_a.add_async(room_id, "agent-target-1", "switch-buddy")

    taken = await pod_b.take_async(room_id, "agent-target-1")
    assert taken is not None
    assert taken.requested_by == "switch-buddy"
    assert await pod_a.take_async(room_id, "agent-target-1") is None


async def test_a_persons_delete_request_is_confirmed_on_another_instance(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)

    await pod_a.request_person_delete_async(room_id, "@ada:local", "agent-1")

    # Someone else's confirm, or one for another agent, takes nothing.
    assert not await pod_b.take_person_delete_async(room_id, "@bob:local", "agent-1")
    assert not await pod_b.take_person_delete_async(room_id, "@ada:local", "agent-2")
    # Nor does an agent's own deletion request see it.
    assert await pod_b.take_async(room_id, "agent-1") is None
    assert await pod_b.take_person_delete_async(room_id, "@ada:local", "agent-1")
    assert not await pod_a.take_person_delete_async(room_id, "@ada:local", "agent-1")


async def test_a_lapsed_persons_delete_request_is_not_confirmed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)

    await pod_a.request_person_delete_async(room_id, "@ada:local", "agent-1")
    async with session_factory() as session:
        await session.execute(
            update(PendingAgentRequest).values(
                expires_at=func.now() - timedelta(seconds=1)
            )
        )
        await session.commit()

    assert not await pod_b.take_person_delete_async(room_id, "@ada:local", "agent-1")
    # Asking again starts a fresh window.
    await pod_b.request_person_delete_async(room_id, "@ada:local", "agent-1")
    assert await pod_a.take_person_delete_async(room_id, "@ada:local", "agent-1")


async def test_concurrent_holds_only_one_succeeds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    results = await asyncio.gather(
        pod_a.hold_change_async(room_id, first),
        pod_b.hold_change_async(room_id, second),
        return_exceptions=True,
    )
    successes = [r for r in results if isinstance(r, HeldChange)]
    conflicts = [r for r in results if isinstance(r, ChangeAlreadyWaiting)]
    assert len(successes) == 1
    assert len(conflicts) == 1


async def _lapse(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> None:
    """Every change held in `room_id` past its expiry."""
    async with session_factory() as session:
        await session.execute(
            update(PendingAgentRequest)
            .where(PendingAgentRequest.room_id == room_id)
            .values(expires_at=func.now() - timedelta(seconds=5))
        )
        await session.commit()


async def test_a_hold_reports_the_databases_expiry_ten_minutes_on(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    async with session_factory() as session:
        before = (await session.execute(select(func.now()))).scalar_one()

    held = await AgentRequests(session_factory=session_factory).hold_change_async(
        room_id, _sample_change()
    )

    async with session_factory() as session:
        stored = await session.scalar(select(PendingAgentRequest.expires_at))
    assert held.expires_at == stored
    assert held.expires_at - before >= timedelta(minutes=10)
    assert held.expires_at - before < timedelta(minutes=11)
    assert held.replaced is None


async def test_a_lapse_is_claimed_once_across_two_instances(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-1", notice_event_id="$notice")
    await pod_a.hold_change_async(room_id, req)
    assert await pod_b.claim_lapsed_async() == []

    await _lapse(session_factory, room_id)
    claims = await asyncio.gather(
        pod_a.claim_lapsed_async(), pod_b.claim_lapsed_async()
    )

    assert sorted(len(claimed) for claimed in claims) == [0, 1]
    [(claimed_room, claimed)] = claims[0] or claims[1]
    assert claimed_room == room_id
    assert claimed.to_payload() == req.to_payload()
    lapsed = await pod_b.lapsed_change_async(room_id, req.agent_name.upper())
    assert lapsed is not None and lapsed.nonce == "n-1"

    # Handed back with another nonce, nothing; with its own, claimable again.
    await pod_a.unclaim_lapsed_async(room_id, req.agent_name, "n-0")
    assert await pod_b.claim_lapsed_async() == []
    await pod_a.unclaim_lapsed_async(room_id, req.agent_name, "n-1")
    assert [r.nonce for _room, r in await pod_b.claim_lapsed_async()] == ["n-1"]


async def test_a_lapsed_change_cannot_be_confirmed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-1")
    await pod_a.hold_change_async(room_id, req)
    await _lapse(session_factory, room_id)
    await pod_a.claim_lapsed_async()

    assert await pod_b.waiting_change_async(room_id, req.agent_name) is None
    assert await pod_b.take_change_async(room_id, req.agent_name) is None
    assert await pod_b.take_change_async(room_id, req.agent_name, nonce="n-1") is None
    assert await pod_a.lapsed_change_async(room_id, req.agent_name) is not None


async def test_reopening_needs_its_nonce_and_a_lapse_and_restarts_the_wait(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-1", notice_event_id="$notice")
    await pod_a.hold_change_async(room_id, req)

    # Still waiting: nothing to reopen.
    assert await pod_b.reopen_change_async(room_id, req.agent_name, "n-1") is None
    await _lapse(session_factory, room_id)
    # Due but not yet announced: not reopened either.
    assert await pod_b.reopen_change_async(room_id, req.agent_name, "n-1") is None
    await pod_a.claim_lapsed_async()
    assert await pod_b.reopen_change_async(room_id, req.agent_name, "n-0") is None

    async with session_factory() as session:
        now = (await session.execute(select(func.now()))).scalar_one()
    reopened = await pod_b.reopen_change_async(room_id, req.agent_name, "n-1")

    assert reopened is not None
    assert reopened.request.to_payload() == req.to_payload()
    assert reopened.expires_at - now >= timedelta(minutes=10)
    waiting = await pod_a.waiting_change_async(room_id, req.agent_name)
    assert waiting is not None and waiting.nonce == "n-1"
    assert await pod_a.lapsed_change_async(room_id, req.agent_name) is None
    assert await pod_a.claim_lapsed_async() == []
    # Only once: a second press finds it waiting, not lapsed.
    assert await pod_a.reopen_change_async(room_id, req.agent_name, "n-1") is None


async def test_a_change_is_deleted_by_its_own_nonce_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod = AgentRequests(session_factory=session_factory)
    req = replace(_sample_change(), nonce="n-1")
    await pod.hold_change_async(room_id, req)
    await _lapse(session_factory, room_id)
    await pod.claim_lapsed_async()

    await pod.delete_change_async(room_id, req.agent_name, "n-0")
    assert await pod.lapsed_change_async(room_id, req.agent_name) is not None
    await pod.delete_change_async(room_id, req.agent_name, "n-1")

    assert await pod.lapsed_change_async(room_id, req.agent_name) is None


async def _old_shape_row(
    session_factory: async_sessionmaker[AsyncSession],
    room_id: str,
    *,
    expired: bool,
) -> None:
    """A change as the release before this one held it: no label, owner name,
    request wording or earlier values."""
    payload = _sample_change().to_payload()
    for field in ("requested_by_label", "owner_name", "asks_to", "before"):
        del payload[field]
    async with session_factory() as session:
        session.add(
            PendingAgentRequest(
                tenant_id=TENANT_ZERO_ID,
                room_id=room_id,
                kind="change",
                target_key="stay-on-track",
                payload=payload,
                expires_at=datetime.now(UTC)
                + (timedelta(seconds=-5) if expired else timedelta(minutes=1)),
            )
        )
        await session.commit()


async def test_an_old_shape_change_that_expires_is_claimed_and_left_alone(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    room_id = await _seed_room(session_factory)
    await _old_shape_row(session_factory, room_id, expired=True)
    pod = AgentRequests(session_factory=session_factory)

    with caplog.at_level(logging.WARNING):
        assert await pod.claim_lapsed_async() == []

    assert "from before this release expired" in caplog.text
    assert "stay-on-track" in caplog.text and room_id in caplog.text
    async with session_factory() as session:
        assert await session.scalar(select(PendingAgentRequest.lapsed_at)) is not None
    assert await pod.claim_lapsed_async() == []
    with pytest.raises(OutdatedChangeRequest):
        await pod.lapsed_change_async(room_id, "stay-on-track")


async def test_a_new_ask_replaces_an_expired_old_shape_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    await _old_shape_row(session_factory, room_id, expired=True)

    held = await AgentRequests(session_factory=session_factory).hold_change_async(
        room_id, _sample_change()
    )

    assert held.replaced is None


async def test_an_old_shape_change_still_waiting_refuses_a_new_ask_clearly(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    await _old_shape_row(session_factory, room_id, expired=False)

    with pytest.raises(ValueError, match="older version of Switch held is already"):
        await AgentRequests(session_factory=session_factory).hold_change_async(
            room_id, _sample_change()
        )


# ── Cross-pod apply_change_request tests (DB payload -> real dispatch) ────────


class _FakeServiceBroker:
    def __init__(self, *, error: ServiceError | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def set_grant(
        self,
        session: AsyncSession,
        *,
        agent: Agent,
        actor_id: str,
        service: str,
        access: str | None,
        tool_mode: str | None,
        tools: list[str] | None,
        resources: dict[str, Any],
    ) -> tuple[object, str | None]:
        self.calls.append(
            {
                "agent_id": agent.id,
                "actor_id": actor_id,
                "service": service,
                "access": access,
                "resources": resources,
            }
        )
        if self.error is not None:
            raise self.error
        return object(), None


class _FakeManagementPort:
    def __init__(self) -> None:
        self.updates: list[tuple[str, str, str, ManagedAgentChanges]] = []
        self.creates: list[tuple[str, str, NewManagedAgent]] = []

    async def update_managed_agent(
        self,
        tenant_id: str,
        owner_id: str,
        agent_id: str,
        changes: ManagedAgentChanges,
        protocol: Any,
    ) -> None:
        self.updates.append((tenant_id, owner_id, agent_id, changes))

    async def create_agent(
        self,
        tenant_id: str,
        owner_id: str,
        spec: NewManagedAgent,
        protocol: Any,
    ) -> None:
        self.creates.append((tenant_id, owner_id, spec))


async def test_apply_service_grant_rebuilt_from_postgres(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    await _seed_owner_and_agent(session_factory)

    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    await pod_a.hold_change_async(room_id, _sample_change())

    taken = await pod_b.take_change_async(room_id, "stay-on-track")
    assert taken is not None
    assert taken.apply is None  # rebuilt from Postgres, no in-memory closure

    broker = _FakeServiceBroker()
    protocol = SimpleNamespace(
        session_factory=session_factory,
        service_broker=broker,
        agent_store=AgentStore(),
    )
    await apply_change_request(protocol, taken)  # type: ignore[arg-type]

    assert broker.calls == [
        {
            "agent_id": "agent-target-1",
            "actor_id": "user-alex",
            "service": "github",
            "access": "read",
            "resources": {"repositories": ["acme/app", "acme/docs"]},
        }
    ]


async def test_apply_service_grant_rechecks_agent_and_broker_errors(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    # 1. Agent without known_agent_type is refused at confirm time.
    await _seed_owner_and_agent(
        session_factory,
        agent_id="agent-unmanaged",
        agent_name="custom-bot",
        known_agent_type=None,
    )
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    await pod_a.hold_change_async(
        room_id,
        _sample_change(agent_id="agent-unmanaged", agent_name="custom-bot"),
    )
    taken = await pod_b.take_change_async(room_id, "custom-bot")
    assert taken is not None
    broker = _FakeServiceBroker()
    protocol = SimpleNamespace(
        session_factory=session_factory,
        service_broker=broker,
        agent_store=AgentStore(),
    )
    with pytest.raises(ValueError, match="cannot be given services"):
        await apply_change_request(protocol, taken)  # type: ignore[arg-type]
    assert broker.calls == []

    # 2. ServiceError from broker (e.g. revoked connection) becomes ValueError.
    await _seed_owner_and_agent(
        session_factory, agent_id="agent-managed-2", agent_name="daily-bot"
    )
    await pod_a.hold_change_async(
        room_id,
        _sample_change(agent_id="agent-managed-2", agent_name="daily-bot"),
    )
    taken_2 = await pod_b.take_change_async(room_id, "daily-bot")
    assert taken_2 is not None
    revoked_protocol = SimpleNamespace(
        session_factory=session_factory,
        service_broker=_FakeServiceBroker(
            error=ServiceError(
                400,
                CONNECTOR_REVOKED,
                "GitHub connection was revoked.",
                retryable=False,
            )
        ),
        agent_store=AgentStore(),
    )
    with pytest.raises(ValueError, match="GitHub connection was revoked"):
        await apply_change_request(revoked_protocol, taken_2)  # type: ignore[arg-type]


async def test_apply_agent_change_rebuilt_from_postgres(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    room_id = await _seed_room(session_factory)
    await _seed_owner_and_agent(session_factory)
    port = _FakeManagementPort()
    monkeypatch.setattr(agent_mgmt_ops, "management_port", lambda: port)

    changes = ManagedAgentChanges(
        provider=None,
        model="claude-sonnet-4-5",
        advanced_config=None,
        instructions=None,
        auto_approve=True,
        auto_mode=None,
        directory=None,
        isolation=None,
        machine=None,
        desired_state=None,
    )
    req = ChangeRequest(
        requested_by_id="agent-buddy-1",
        requested_by="switch-buddy",
        requested_by_label="switch-buddy",
        owner_id="user-alex",
        owner_name="Alex Rivera",
        agent_name="stay-on-track",
        agent_id="agent-target-1",
        asks_to="change **stay-on-track**",
        before={"auto_approve": False, "addressing": None},
        fields=("auto_approve", "model", "addressing"),
        summary=("bypass mode on", "model `claude-sonnet-4-5`"),
        action={
            "kind": "agent_change",
            "tenant_id": TENANT_ZERO_ID,
            "agent_id": "agent-target-1",
            "changes": _serialize_managed_changes(changes),
            "addressing": "owner_only",
        },
    )

    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    await pod_a.hold_change_async(room_id, req)
    taken = await pod_b.take_change_async(room_id, "stay-on-track")
    assert taken is not None
    assert taken.apply is None

    store = AgentStore()
    protocol = SimpleNamespace(
        session_factory=session_factory,
        service_broker=None,
        agent_store=store,
    )
    await apply_change_request(protocol, taken)  # type: ignore[arg-type]

    assert len(port.updates) == 1
    assert port.updates[0][1] == "user-alex"
    assert port.updates[0][2] == "agent-target-1"
    assert port.updates[0][3] == changes

    async with session_factory() as session:
        updated = await store.get(session, "agent-target-1")
        assert updated is not None
        assert updated.addressing_policy is not None


async def test_apply_new_agent_rebuilt_from_postgres_and_rechecks_collision(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    room_id = await _seed_room(session_factory)
    port = _FakeManagementPort()
    monkeypatch.setattr(agent_mgmt_ops, "management_port", lambda: port)

    spec = NewManagedAgent(
        name="fresh-helper",
        description="Helps with triage",
        display_name=None,
        icon_url=None,
        machine="machine-1",
        provider="claude-code",
        model=None,
        advanced_config={},
        instructions="",
        directory=None,
        auto_mode=None,
        auto_approve=True,
        isolation="shared",
        start=True,
        created_by_agent_id="agent-buddy-1",
    )
    req = ChangeRequest(
        requested_by_id="agent-buddy-1",
        requested_by="switch-buddy",
        requested_by_label="switch-buddy",
        owner_id="user-alex",
        owner_name="Alex Rivera",
        agent_name=spec.name,
        agent_id=None,
        asks_to="create the agent `fresh-helper`",
        before={},
        fields=("new_agent", "auto_approve"),
        summary=("on machine `laptop`, run by `claude-code`",),
        action={
            "kind": "new_agent",
            "tenant_id": TENANT_ZERO_ID,
            "spec": _serialize_new_agent(spec),
        },
    )

    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    await pod_a.hold_change_async(room_id, req)
    taken = await pod_b.take_change_async(room_id, spec.name)
    assert taken is not None
    assert taken.apply is None

    protocol = SimpleNamespace(
        session_factory=session_factory,
        service_broker=None,
        agent_store=AgentStore(),
    )
    await apply_change_request(protocol, taken)  # type: ignore[arg-type]
    assert port.creates == [(TENANT_ZERO_ID, "user-alex", spec)]

    # If an agent with the same name now exists, confirm refuses cleanly.
    await _seed_owner_and_agent(
        session_factory, agent_id="agent-dup", agent_name=spec.name
    )
    await pod_a.hold_change_async(room_id, req)
    taken_2 = await pod_b.take_change_async(room_id, spec.name)
    assert taken_2 is not None
    with pytest.raises(ValueError, match="already exists"):
        await apply_change_request(protocol, taken_2)  # type: ignore[arg-type]
    assert len(port.creates) == 1
