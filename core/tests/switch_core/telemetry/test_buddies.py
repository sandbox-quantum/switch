"""Which agents are someone's switch-buddy, and the buddy events reported as
their owner's."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    TemplateInstall,
    TemplateInstallResource,
    User,
)
from switch_core.room_service import RoomService
from switch_core.telemetry.attribution import attributed
from switch_core.telemetry.buddies import (
    BUDDY_TEMPLATE_ID,
    as_owners,
    buddies_by_client,
    find_buddy,
    known_agent_type_of_provider,
)
from tests.telemetry_records import recording_telemetry


async def _agent(
    session: AsyncSession, *, template_id: str | None
) -> tuple[Agent, str]:
    """An agent, made by a run of `template_id` when one is given, and its
    owner."""
    slug = uuid.uuid4().hex[:10]
    owner = User(name="o", email=f"o-{slug}@test", role="user", password_hash="x")
    session.add(owner)
    await session.flush()
    client = Client(transport_user_id=f"@a-{slug}:test", display_name="a", type="agent")
    key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{slug}",
        encrypted_key="enc",
        label="t",
        type="agent",
    )
    session.add_all([client, key])
    await session.flush()
    agent = Agent(
        name=f"agent-{slug[:6]}",
        description="d",
        agent_type="session_addressable",
        connector_type="http",
        integration_profile={},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=owner.id,
        metadata_={},
    )
    session.add(agent)
    await session.flush()
    if template_id is not None:
        install = TemplateInstall(
            owner_id=owner.id,
            source="official",
            template_id=template_id,
            template_name="t",
            revision=1,
            inputs={},
            builtins={},
        )
        session.add(install)
        await session.flush()
        session.add(
            TemplateInstallResource(
                install_id=install.id, key="k", agent_id=agent.id, fingerprints={}
            )
        )
        await session.flush()
    return agent, owner.id


async def test_only_an_agent_the_buddy_template_made_is_a_buddy(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        buddy, owner = await _agent(session, template_id=BUDDY_TEMPLATE_ID)
        other, _ = await _agent(session, template_id="official:switch-expert")
        plain, _ = await _agent(session, template_id=None)
        await session.commit()

        found = await find_buddy(session, TENANT_ZERO_ID, buddy.id)
        assert found is not None and found.owner == owner
        assert await find_buddy(session, TENANT_ZERO_ID, other.id) is None
        assert await find_buddy(session, TENANT_ZERO_ID, plain.id) is None
        by_client = await buddies_by_client(session, TENANT_ZERO_ID)
        assert set(by_client) == {buddy.client_id}


async def test_a_buddy_event_is_its_owners_through_whatever_came() -> None:
    with attributed("agent", person=None):
        assert as_owners("owner-1").source == "agent"
        assert as_owners("owner-1").person == "owner-1"


def test_a_provider_is_reported_by_its_runtime() -> None:
    assert known_agent_type_of_provider("claude") == "claude-code"
    assert known_agent_type_of_provider("codex") == "codex"
    assert known_agent_type_of_provider("something-new") == "other"


def _room_service(
    session_factory: async_sessionmaker[AsyncSession], telemetry: object
) -> RoomService:
    """Only `_session_factory` and `_telemetry` are reached by
    `_report_buddy_room`."""
    return RoomService(
        provisioning=None,  # type: ignore[arg-type]
        room_store=None,  # type: ignore[arg-type]
        agent_store=None,  # type: ignore[arg-type]
        client_lifecycle=None,  # type: ignore[arg-type]
        collab_lifecycle=None,  # type: ignore[arg-type]
        collab_bridge_store=None,  # type: ignore[arg-type]
        resource_service=None,  # type: ignore[arg-type]
        session_factory=session_factory,
        room_cache=None,  # type: ignore[arg-type]
        telemetry=telemetry,  # type: ignore[arg-type]
    )


_ROOM = {
    "channel_type": "channel_private",
    "bridge_platform": "slack",
    "agent_count": 2,
    "human_count": 1,
}


async def test_a_room_the_buddy_made_is_its_owners(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    telemetry, sink = recording_telemetry()
    async with session_factory() as session:
        buddy, owner = await _agent(session, template_id=BUDDY_TEMPLATE_ID)
        plain, _ = await _agent(session, template_id=None)
        await session.commit()
    service = _room_service(session_factory, telemetry)

    await service._report_buddy_room(TENANT_ZERO_ID, plain.id, dict(_ROOM))
    await service._report_buddy_room(TENANT_ZERO_ID, buddy.id, dict(_ROOM))

    assert sink.events("buddy_room_created") == [_ROOM]
    (record,) = sink.sent
    assert record.identity["user_id"] == telemetry.person_ids(owner).user_id  # type: ignore[union-attr]
