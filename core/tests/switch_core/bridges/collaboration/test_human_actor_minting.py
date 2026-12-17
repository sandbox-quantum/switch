"""A person's human actor is the client row and the row saying whose it is.

Written apart, a creation cut short between them (a bridge stopping on a
handover cancels its member sync, a process dies) left a client that stood for
nobody under the person's localpart: every later message from them met it,
waited for its owner to be written, and failed, for good. Both are now
written in one transaction, and a client left that way by an older version is
stepped around.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.integrity import is_unique_violation
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    ExternalUser,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.tenant_context import tenant_scope
from tests.ownership import NeverOwned

SERVER = "test"
PERSON_ID = "U-ada"
PERSON_NAME = "ada"


class _Started:
    """Stands in for starting a client's actor, which these tests don't need:
    the first start is cut short when asked to, as a stopping bridge cuts it."""

    def __init__(self, cut_short: bool) -> None:
        self.cut_short = cut_short

    def __call__(self, record: Client) -> SimpleNamespace:
        if self.cut_short:
            self.cut_short = False
            raise asyncio.CancelledError
        return SimpleNamespace(
            client_id=record.id, transport_user_id=record.transport_user_id
        )


class _Adapter:
    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        pass


class _Meeting:
    """Stands in for the agent-name check each mint makes before writing,
    holding every process there until all have looked: none has written yet,
    as two processes minting the same moment."""

    def __init__(self, processes: int) -> None:
        self.barrier = asyncio.Barrier(processes)

    async def get_by_name(self, session: AsyncSession, name: str) -> None:
        await self.barrier.wait()


def _lifecycle(
    session_factory: async_sessionmaker[AsyncSession], started: _Started
) -> ClientLifecycleService:
    service = ClientLifecycleService(
        provisioning=MagicMock(),
        client_store=ClientStore(),
        tenant_store=TenantStore(),
        client_factory=MagicMock(),
        session_factory=session_factory,
        config=SimpleNamespace(id_server_name=SERVER),  # type: ignore[arg-type]
        tenants_isolated=True,
        ownership=NeverOwned(),  # type: ignore[arg-type]
        cursor_writer=MagicMock(),
    )
    service.start_client = started  # type: ignore[method-assign,assignment]
    return service


async def _bridge(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        consumer = Client(
            transport_user_id=f"@bridge:{SERVER}",
            display_name="bridge",
            type="collaboration_bridge",
        )
        session.add(consumer)
        await session.flush()
        bridge = CollaborationBridge(
            type="zulip", display_name="Zulip", client_id=consumer.id, status="active"
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


def _core(
    session_factory: async_sessionmaker[AsyncSession],
    bridge_id: str,
    lifecycle: ClientLifecycleService,
) -> CollaborationCore:
    core = object.__new__(CollaborationCore)
    core._bridge_id = bridge_id
    core._bridge_type = "zulip"
    core._bridge_tenant_id = TENANT_ZERO_ID
    core._id_server_name = SERVER
    core._adapter = _Adapter()  # type: ignore[assignment]
    core._session_factory = session_factory
    core._client_store = ClientStore()
    core._external_user_store = ExternalUserStore()
    core._agent_store = AgentStore()
    core._client_lifecycle = lifecycle
    core._human_actors = {}
    core._human_actor_locks = {}
    core._human_user_ids = set()
    return core


def _localpart(bridge_id: str, name: str = PERSON_NAME) -> str:
    return f"switch-zulip-{bridge_id}-{name.replace('.', '-')}"


def _digest(person_id: str) -> str:
    return hashlib.blake2b(person_id.encode(), digest_size=4).hexdigest()


async def _nobodys(
    session_factory: async_sessionmaker[AsyncSession], localpart: str
) -> None:
    """A client an older version left standing for nobody."""
    async with session_factory() as session:
        session.add(
            Client(
                transport_user_id=f"@{localpart}:{SERVER}",
                display_name=PERSON_NAME,
                type="user",
            )
        )
        await session.commit()


async def _people(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> list[tuple[str, str]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(ExternalUser.external_user_id, Client.transport_user_id)
            .join(Client, Client.id == ExternalUser.client_id)
            .where(ExternalUser.bridge_id == bridge_id)
        )
        return [(person, user) for person, user in rows.all()]


@pytest.mark.asyncio
async def test_a_creation_cut_short_leaves_the_person_reachable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge(session_factory)
    core = _core(
        session_factory, bridge_id, _lifecycle(session_factory, _Started(True))
    )

    with tenant_scope(TENANT_ZERO_ID):
        with pytest.raises(asyncio.CancelledError):
            await core._create_human_actor(PERSON_ID, PERSON_NAME)
        client_id = await asyncio.wait_for(
            core._create_human_actor(PERSON_ID, PERSON_NAME), timeout=1.0
        )

    async with session_factory() as session:
        person = await ExternalUserStore().get_by_client_id(session, client_id)
    assert person is not None and person.external_user_id == PERSON_ID
    assert await _people(session_factory, bridge_id) == [
        (PERSON_ID, f"@{_localpart(bridge_id)}:{SERVER}")
    ]


@pytest.mark.asyncio
async def test_a_client_left_standing_for_nobody_is_stepped_around(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collaboration_core, "_HUMAN_ACTOR_MINTING_SECONDS", 0.2)
    bridge_id = await _bridge(session_factory)
    await _nobodys(session_factory, _localpart(bridge_id))
    core = _core(
        session_factory, bridge_id, _lifecycle(session_factory, _Started(False))
    )

    with tenant_scope(TENANT_ZERO_ID):
        await core._create_human_actor(PERSON_ID, PERSON_NAME)

    assert await _people(session_factory, bridge_id) == [
        (PERSON_ID, f"@{_localpart(bridge_id)}-{_digest(PERSON_ID)}:{SERVER}")
    ]


@pytest.mark.asyncio
async def test_a_person_whose_localparts_are_both_held_by_nobody_still_gets_one(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collaboration_core, "_HUMAN_ACTOR_MINTING_SECONDS", 0.2)
    bridge_id = await _bridge(session_factory)
    taken = {
        f"@{_localpart(bridge_id)}:{SERVER}",
        f"@{_localpart(bridge_id)}-{_digest(PERSON_ID)}:{SERVER}",
    }
    for user_id in taken:
        await _nobodys(session_factory, user_id.removeprefix("@").split(":")[0])
    core = _core(
        session_factory, bridge_id, _lifecycle(session_factory, _Started(False))
    )

    with tenant_scope(TENANT_ZERO_ID):
        await core._create_human_actor(PERSON_ID, PERSON_NAME)

    [(person, user_id)] = await _people(session_factory, bridge_id)
    assert person == PERSON_ID
    assert user_id.startswith(f"@{_localpart(bridge_id)}-") and user_id not in taken


@pytest.mark.asyncio
async def test_two_processes_minting_one_person_make_one_human_actor(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge(session_factory)
    meeting = _Meeting(2)
    cores = [
        _core(session_factory, bridge_id, _lifecycle(session_factory, _Started(False)))
        for _ in range(2)
    ]
    for core in cores:
        core._agent_store = meeting  # type: ignore[assignment]

    with tenant_scope(TENANT_ZERO_ID):
        first, second = await asyncio.wait_for(
            asyncio.gather(
                *(core._create_human_actor(PERSON_ID, PERSON_NAME) for core in cores)
            ),
            timeout=5.0,
        )

    assert first == second
    assert await _people(session_factory, bridge_id) == [
        (PERSON_ID, f"@{_localpart(bridge_id)}:{SERVER}")
    ]


@pytest.mark.asyncio
async def test_two_people_whose_names_sanitize_alike_minted_at_once_get_one_each(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge(session_factory)
    meeting = _Meeting(2)
    people = [("U-ann1", "ann.marie"), ("U-ann2", "ann-marie")]
    cores = [
        _core(session_factory, bridge_id, _lifecycle(session_factory, _Started(False)))
        for _ in people
    ]
    for core in cores:
        core._agent_store = meeting  # type: ignore[assignment]

    with tenant_scope(TENANT_ZERO_ID):
        ids = await asyncio.wait_for(
            asyncio.gather(
                *(
                    core._create_human_actor(person_id, name)
                    for core, (person_id, name) in zip(cores, people, strict=True)
                )
            ),
            timeout=5.0,
        )

    assert len(set(ids)) == 2
    shared = _localpart(bridge_id, "ann-marie")
    held = dict(await _people(session_factory, bridge_id))
    assert set(held) == {"U-ann1", "U-ann2"}
    for person_id, user_id in held.items():
        assert user_id in {
            f"@{shared}:{SERVER}",
            f"@{shared}-{_digest(person_id)}:{SERVER}",
        }
    assert len(set(held.values())) == 2


@pytest.mark.asyncio
async def test_a_bridge_gone_mid_creation_is_not_taken_for_a_held_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core = _core(
        session_factory, str(uuid.uuid4()), _lifecycle(session_factory, _Started(False))
    )

    with tenant_scope(TENANT_ZERO_ID), pytest.raises(IntegrityError) as raised:
        await core._create_human_actor(PERSON_ID, PERSON_NAME)

    assert not is_unique_violation(raised.value)
    async with session_factory() as session:
        left = await session.execute(
            select(Client.id).where(Client.display_name == PERSON_NAME)
        )
    assert left.all() == []


@pytest.mark.asyncio
async def test_two_processes_minting_one_person_under_two_names_make_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A rename seen by one process before the other: each tries the person's
    localpart under the name it knows, and only one may stand for them."""
    bridge_id = await _bridge(session_factory)
    meeting = _Meeting(2)
    cores = [
        _core(session_factory, bridge_id, _lifecycle(session_factory, _Started(False)))
        for _ in range(2)
    ]
    for core in cores:
        core._agent_store = meeting  # type: ignore[assignment]

    with tenant_scope(TENANT_ZERO_ID):
        first, second = await asyncio.wait_for(
            asyncio.gather(
                cores[0]._create_human_actor(PERSON_ID, PERSON_NAME),
                cores[1]._create_human_actor(PERSON_ID, "ada.lovelace"),
            ),
            timeout=5.0,
        )

    assert first == second
    [(person, _user_id)] = await _people(session_factory, bridge_id)
    assert person == PERSON_ID
    async with session_factory() as session:
        clients = await session.execute(select(Client.id).where(Client.type == "user"))
    assert clients.scalars().all() == [first]
