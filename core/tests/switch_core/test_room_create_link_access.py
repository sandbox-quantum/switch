"""Creating a room that attaches references and packages or links rooms by
id: what the creator may not see is not found, exactly as an id that names
nothing is, so guessing ids confirms nothing; what they may see but not
attach or link is refused, saying so. Real Postgres."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.resource.service import ResourceService
from switch_core.db.models import (
    Package,
    Reference,
    Room,
    User,
    package_references,
    room_agents,
    room_packages,
    room_references,
)
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import LinkedRoomSpec, RoomCreateConfig, RoomService
from tests.switch_core.gateway.agent_route_harness import add_agent

UNKNOWN = "00000000-0000-0000-0000-00000000dead"


def _service(session_factory: async_sessionmaker[AsyncSession]) -> RoomService:
    # `_validate_attachments` reads only rooms, references and packages.
    svc = object.__new__(RoomService)
    svc._session_factory = session_factory  # type: ignore[attr-defined]
    svc._room_store = RoomStore()  # type: ignore[attr-defined]
    svc._resource_service = ResourceService(  # type: ignore[attr-defined]
        reference_store=ReferenceStore(),
        reference_type_store=ReferenceTypeStore(),
        document_store=DocumentStore(),
        package_store=PackageStore(),
        room_link_store=RoomLinkStore(),
        session_factory=session_factory,
    )
    return svc


def _config(
    user_id: str,
    *,
    reference_ids: list[str] | None = None,
    package_ids: list[str] | None = None,
    linked_room: str | None = None,
) -> RoomCreateConfig:
    return RoomCreateConfig(
        name="new",
        description="d",
        reference_ids=reference_ids,
        package_ids=package_ids,
        linked_rooms=(
            [LinkedRoomSpec(target_room_id=linked_room, label="see also")]
            if linked_room
            else None
        ),
        acting_user_id=user_id,
        acting_is_admin=False,
    )


def _room(name: str, owner_id: str, visibility: str) -> Room:
    return Room(
        transport_room_id=f"!{name}:test",
        name=name,
        description="secret",
        owner_id=owner_id,
        read_visibility=visibility,
        write_visibility="private",
    )


@dataclass
class World:
    owner: str
    other: str
    # Private to the owner, and nowhere `other` can see.
    hidden_room: str
    hidden_reference: str
    hidden_package: str
    # Private to the owner, but `other` is in this room through an agent of
    # theirs, and the room shares the reference and package attached to it.
    shared_room: str
    shared_reference: str
    shared_package: str


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    async with session_factory() as session:
        owner = User(name="owner", email="owner@example.invalid", role="user")
        other = User(name="other", email="other@example.invalid", role="user")
        session.add_all([owner, other])
        await session.flush()
        hidden_room = _room("hidden", owner.id, "private")
        shared_room = _room("shared", owner.id, "private")
        session.add_all([hidden_room, shared_room])
        refs = [
            Reference(
                owner_id=owner.id,
                type="github",
                name=name,
                description="",
                instructions="",
                value={"urls": ["https://github.com/example/project"]},
                read_visibility="private",
                write_visibility="private",
            )
            for name in ("hidden", "shared")
        ]
        packages = [
            Package(
                owner_id=owner.id,
                name=name,
                description="",
                instructions="",
                read_visibility="private",
                write_visibility="private",
            )
            for name in ("hidden", "shared")
        ]
        session.add_all([*refs, *packages])
        await session.flush()
        agent = await add_agent(session, name="others-agent", owner_id=other.id)
        await session.execute(
            insert(room_agents).values(room_id=shared_room.id, agent_id=agent.id)
        )
        await session.execute(
            insert(room_references).values(
                room_id=shared_room.id, reference_id=refs[1].id
            )
        )
        await session.execute(
            insert(room_packages).values(
                room_id=shared_room.id, package_id=packages[1].id
            )
        )
        # In the hidden package too, so a package she can't see doesn't
        # count as seeing the hidden reference.
        await session.execute(
            insert(package_references).values(
                package_id=packages[0].id, reference_id=refs[0].id
            )
        )
        await session.commit()
        return World(
            owner=owner.id,
            other=other.id,
            hidden_room=hidden_room.id,
            hidden_reference=refs[0].id,
            hidden_package=packages[0].id,
            shared_room=shared_room.id,
            shared_reference=refs[1].id,
            shared_package=packages[1].id,
        )


async def _refusal(svc: RoomService, config: RoomCreateConfig) -> tuple[type, str]:
    with pytest.raises(Exception) as raised:
        await svc._validate_attachments(config)
    return type(raised.value), str(raised.value).replace(UNKNOWN, "{id}")


@pytest.mark.parametrize(
    ("field", "hidden"),
    [
        ("reference_ids", "hidden_reference"),
        ("package_ids", "hidden_package"),
        ("linked_room", "hidden_room"),
    ],
)
async def test_what_they_may_not_see_answers_as_an_unknown_id(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    field: str,
    hidden: str,
) -> None:
    svc = _service(session_factory)
    hidden_id = getattr(world, hidden)

    def config(user_id: str, item: str) -> RoomCreateConfig:
        value: str | list[str] = item if field == "linked_room" else [item]
        return _config(user_id, **{field: value})  # type: ignore[arg-type]

    unknown = await _refusal(svc, config(world.other, UNKNOWN))
    private = await _refusal(svc, config(world.other, hidden_id))
    assert unknown[0] is ValueError
    assert private == (ValueError, unknown[1].replace("{id}", hidden_id))
    # Its owner attaches or links it.
    await svc._validate_attachments(config(world.owner, hidden_id))


async def test_what_they_may_see_but_not_attach_or_link_is_refused(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> None:
    """She is in the shared room, so she sees it and what it shares, but she
    may not attach its owner's private reference or package elsewhere, nor
    link to a room whose name a link would show to people outside it."""
    svc = _service(session_factory)
    with pytest.raises(PermissionError, match="cannot attach reference"):
        await svc._validate_attachments(
            _config(world.other, reference_ids=[world.shared_reference])
        )
    with pytest.raises(PermissionError, match="cannot attach package"):
        await svc._validate_attachments(
            _config(world.other, package_ids=[world.shared_package])
        )
    with pytest.raises(PermissionError, match="cannot link"):
        await svc._validate_attachments(
            _config(world.other, linked_room=world.shared_room)
        )
