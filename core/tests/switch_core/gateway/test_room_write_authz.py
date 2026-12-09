"""Regression tests for CHOO-643 — the gateway reference-attach / room-link
endpoints must check WRITE access to the target room.

Before the fix these handlers authorized access to the *reference* (or, for
links, nothing at all) but never checked that the caller could write the
room they were mutating, so any authenticated user could attach references
to / link rooms they did not own (IDOR). The route coroutines are exercised
directly against real Postgres with real stores.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.resource.service import ResourceService
from switch_core.db.models import Reference, Room, User, room_agents
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.references import attach_reference_to_room
from switch_core.gateway.room_links import create_linked_room, delete_linked_room
from switch_core.gateway.schemas import LinkedRoomCreateRequest
from tests.switch_core.gateway.agent_route_harness import add_agent

_ROOM_STORE = RoomStore()
_USER_STORE = UserStore()


async def _is_admin(session: AsyncSession, user: User) -> bool:
    """The bit `get_tenant_is_admin` hands the route, resolved the same way.

    Passing a literal here would test the handler against an admin bit no
    dependency could have produced; reading it through the store keeps the
    role on the user row meaningful.
    """
    return await _USER_STORE.administers(session, user)


def _resource_service(
    session_factory: async_sessionmaker[AsyncSession],
) -> ResourceService:
    return ResourceService(
        reference_store=ReferenceStore(),
        reference_type_store=ReferenceTypeStore(),
        document_store=DocumentStore(),
        package_store=PackageStore(),
        room_link_store=RoomLinkStore(),
        session_factory=session_factory,
    )


async def _add_user(session: AsyncSession, *, name: str, role: str = "user") -> User:
    user = User(name=name, email=f"{name}@example.com", role=role)
    session.add(user)
    await session.flush()
    return user


async def _add_room(
    session: AsyncSession,
    *,
    name: str,
    owner_id: str | None,
    read_visibility: str = "private",
    write_visibility: str = "private",
) -> Room:
    room = Room(
        transport_room_id=f"!{name}:test",
        name=name,
        description=f"{name} desc",
        owner_id=owner_id,
        read_visibility=read_visibility,
        write_visibility=write_visibility,
    )
    session.add(room)
    await session.flush()
    return room


async def _add_reference(session: AsyncSession, *, owner_id: str) -> Reference:
    ref = Reference(
        owner_id=owner_id,
        read_visibility="private",
        write_visibility="private",
        type="github",
        name="repo",
        description="d",
        instructions="",
        value={"urls": ["https://github.com/x/y"]},
    )
    session.add(ref)
    await session.flush()
    return ref


class TestAttachReferenceRoomWriteAuthz:
    async def test_non_owner_cannot_attach_to_private_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            room = await _add_room(session, name="r1", owner_id=owner.id)
            # `other` owns the reference, so the failure can only come from the
            # room-write check — not from a reference-read denial.
            ref = await _add_reference(session, owner_id=other.id)
            svc = _resource_service(session_factory)

            with pytest.raises(HTTPException) as exc:
                await attach_reference_to_room(
                    room.id,
                    ref.id,
                    session,
                    svc,
                    _ROOM_STORE,
                    _USER_STORE,
                    other,
                    await _is_admin(session, other),
                )

            # A private room they are not in is not there for them.
            assert exc.value.status_code == 404
            assert await svc.list_room_references(session, room.id) == []

    async def test_owner_can_attach(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            room = await _add_room(session, name="r1", owner_id=owner.id)
            ref = await _add_reference(session, owner_id=owner.id)
            svc = _resource_service(session_factory)

            detail = await attach_reference_to_room(
                room.id,
                ref.id,
                session,
                svc,
                _ROOM_STORE,
                _USER_STORE,
                owner,
                await _is_admin(session, owner),
            )

            assert detail.id == ref.id
            attached = await svc.list_room_references(session, room.id)
            assert [r.id for r in attached] == [ref.id]

    async def test_admin_can_attach_to_room_they_dont_own(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            admin = await _add_user(session, name="admin", role="admin")
            room = await _add_room(session, name="r1", owner_id=owner.id)
            ref = await _add_reference(session, owner_id=admin.id)
            svc = _resource_service(session_factory)

            detail = await attach_reference_to_room(
                room.id,
                ref.id,
                session,
                svc,
                _ROOM_STORE,
                _USER_STORE,
                admin,
                await _is_admin(session, admin),
            )

            assert detail.id == ref.id

    async def test_public_write_no_longer_lets_a_bystander_attach(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Attaching is for those in the room (`room_policy`); a room's write
        # visibility grants nothing.
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            room = await _add_room(
                session,
                name="r1",
                owner_id=owner.id,
                read_visibility="public",
                write_visibility="public",
            )
            ref = await _add_reference(session, owner_id=other.id)
            svc = _resource_service(session_factory)

            with pytest.raises(HTTPException) as exc:
                await attach_reference_to_room(
                    room.id,
                    ref.id,
                    session,
                    svc,
                    _ROOM_STORE,
                    _USER_STORE,
                    other,
                    await _is_admin(session, other),
                )
            assert exc.value.status_code == 403

    async def test_someone_in_the_room_attaches(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            room = await _add_room(
                session,
                name="r1",
                owner_id=owner.id,
                read_visibility="private",
                write_visibility="private",
            )
            theirs = await add_agent(session, name="theirs", owner_id=other.id)
            await session.execute(
                room_agents.insert().values(room_id=room.id, agent_id=theirs.id)
            )
            ref = await _add_reference(session, owner_id=other.id)
            svc = _resource_service(session_factory)

            detail = await attach_reference_to_room(
                room.id,
                ref.id,
                session,
                svc,
                _ROOM_STORE,
                _USER_STORE,
                other,
                await _is_admin(session, other),
            )

            assert detail.id == ref.id

    async def test_missing_room_is_404(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _add_user(session, name="owner")
            ref = await _add_reference(session, owner_id=user.id)
            svc = _resource_service(session_factory)

            with pytest.raises(HTTPException) as exc:
                await attach_reference_to_room(
                    "missing-room",
                    ref.id,
                    session,
                    svc,
                    _ROOM_STORE,
                    _USER_STORE,
                    user,
                    await _is_admin(session, user),
                )

            assert exc.value.status_code == 404


class TestCreateLinkedRoomWriteAuthz:
    async def test_non_owner_cannot_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            source = await _add_room(session, name="src", owner_id=owner.id)
            target = await _add_room(session, name="tgt", owner_id=owner.id)
            svc = _resource_service(session_factory)
            req = LinkedRoomCreateRequest(target_room_id=target.id, label="rel")

            with pytest.raises(HTTPException) as exc:
                await create_linked_room(
                    source.id,
                    req,
                    session,
                    svc,
                    _ROOM_STORE,
                    other,
                    await _is_admin(session, other),
                )

            # A private room they are not in is not there for them.
            assert exc.value.status_code == 404
            assert await svc.list_linked_rooms_for_room(session, source.id) == []

    async def test_owner_can_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            source = await _add_room(session, name="src", owner_id=owner.id)
            target = await _add_room(session, name="tgt", owner_id=owner.id)
            svc = _resource_service(session_factory)
            req = LinkedRoomCreateRequest(target_room_id=target.id, label="rel")

            detail = await create_linked_room(
                source.id,
                req,
                session,
                svc,
                _ROOM_STORE,
                owner,
                await _is_admin(session, owner),
            )

            assert detail.target_room_id == target.id
            links = await svc.list_linked_rooms_for_room(session, source.id)
            assert [link["target_room_id"] for link in links] == [target.id]

    async def test_cannot_link_to_a_private_room_one_cannot_read(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            source = await _add_room(session, name="src", owner_id=other.id)
            target = await _add_room(session, name="tgt", owner_id=owner.id)
            svc = _resource_service(session_factory)
            req = LinkedRoomCreateRequest(target_room_id=target.id, label="rel")

            with pytest.raises(HTTPException) as exc:
                await create_linked_room(
                    source.id,
                    req,
                    session,
                    svc,
                    _ROOM_STORE,
                    other,
                    await _is_admin(session, other),
                )

            assert exc.value.status_code == 404
            assert await svc.list_linked_rooms_for_room(session, source.id) == []


class TestDeleteLinkedRoomWriteAuthz:
    async def test_non_owner_cannot_delete_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            other = await _add_user(session, name="other")
            source = await _add_room(session, name="src", owner_id=owner.id)
            target = await _add_room(session, name="tgt", owner_id=owner.id)
            svc = _resource_service(session_factory)
            await svc.attach_linked_room(
                session, source_room_id=source.id, target_room_id=target.id, label="rel"
            )

            with pytest.raises(HTTPException) as exc:
                await delete_linked_room(
                    source.id,
                    target.id,
                    session,
                    svc,
                    _ROOM_STORE,
                    other,
                    await _is_admin(session, other),
                )

            # A private room they are not in is not there for them.
            assert exc.value.status_code == 404
            links = await svc.list_linked_rooms_for_room(session, source.id)
            assert [link["target_room_id"] for link in links] == [target.id]

    async def test_owner_can_delete_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _add_user(session, name="owner")
            source = await _add_room(session, name="src", owner_id=owner.id)
            target = await _add_room(session, name="tgt", owner_id=owner.id)
            svc = _resource_service(session_factory)
            await svc.attach_linked_room(
                session, source_room_id=source.id, target_room_id=target.id, label="rel"
            )

            resp = await delete_linked_room(
                source.id,
                target.id,
                session,
                svc,
                _ROOM_STORE,
                owner,
                await _is_admin(session, owner),
            )

            assert resp.status_code == 204
            assert await svc.list_linked_rooms_for_room(session, source.id) == []
