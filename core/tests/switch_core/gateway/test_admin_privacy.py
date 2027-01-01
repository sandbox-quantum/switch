"""Administering a workspace shows nobody what someone else keeps private.

A workspace admin, and an organization admin with no membership row in the
workspace, see and change another member's private room, chat, agent and
library items only as any member would. What they keep is administering:
deleting an agent, seeing and removing devices and managed agents, and
reading what is open to the whole workspace. The platform operator is the
one standing that still reads everything.

Asked over HTTP of the app the server mounts (the role matrix's harness),
against real Postgres.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.transfer import count_handed_over, hand_over_everything
from switch_core.db.models import (
    Document,
    Package,
    Reference,
    Room,
    RoomAdmin,
    Template,
    TenantMember,
    User,
    room_agents,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.role_matrix.access import OK
from tests.switch_core.gateway.role_matrix.harness import (
    TENANT,
    People,
    Persona,
    build_gateway,
    client,
    seed_people,
)
from tests.switch_core.gateway.role_matrix.world import World

ADMINS = (Persona.WORKSPACE_ADMIN, Persona.ORG_ADMIN)


@dataclass
class Asker:
    session_factory: async_sessionmaker[AsyncSession]
    gateway: FastAPI
    people: People
    http: httpx.AsyncClient
    world: World

    async def ask(
        self, persona: Persona, method: str, path: str, json: Any = None
    ) -> httpx.Response:
        return await self.http.request(
            method,
            f"/gateway{path}",
            json=json,
            headers=self.people.headers(persona),
        )

    def id_of(self, persona: Persona) -> str:
        return self.people.ids[persona]


@pytest.fixture
async def asker(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[Asker]:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        # Everything in it is the owner's, and private where it has a
        # visibility.
        world = World(session_factory, people, Persona.OWNER.value, http, gateway)
        yield Asker(session_factory, gateway, people, http, world)


def _ids(response: httpx.Response, key: str) -> set[str]:
    assert response.status_code == 200, response.text
    return {row[key] for row in response.json()}


async def _own_agent(asker: Asker, persona: Persona) -> str:
    """An agent of `persona`'s own, to try to bring in somewhere."""
    with tenant_scope(TENANT):
        async with asker.session_factory() as session:
            agent = await add_agent(
                session, name=f"privacy-{persona.value}", owner_id=asker.id_of(persona)
            )
            await session.commit()
            return agent.id


class TestAPrivateRoom:
    async def test_is_hidden_from_admins_and_shown_to_the_operator(
        self, asker: Asker
    ) -> None:
        room = await asker.world.room()
        for persona in ADMINS:
            assert room not in _ids(await asker.ask(persona, "GET", "/rooms"), "id")
            assert (
                await asker.ask(persona, "GET", f"/rooms/{room}")
            ).status_code == 404
            assert (
                await asker.ask(persona, "GET", f"/rooms/{room}/yaml")
            ).status_code == 404
        operator = Persona.OPERATOR
        assert room in _ids(await asker.ask(operator, "GET", "/rooms"), "id")
        assert (await asker.ask(operator, "GET", f"/rooms/{room}")).status_code == 200
        assert (
            await asker.ask(operator, "GET", f"/rooms/{room}/yaml")
        ).status_code == 200

    async def test_admins_cannot_get_themselves_or_their_agents_into_it(
        self, asker: Asker
    ) -> None:
        room = await asker.world.room()
        for persona in ADMINS:
            me = asker.id_of(persona)
            agent = await _own_agent(asker, persona)
            refused = {
                "add their agent": await asker.ask(
                    persona, "POST", f"/rooms/{room}/agents", {"agent_ids": [agent]}
                ),
                "add people": await asker.ask(
                    persona, "POST", f"/rooms/{room}/users", {"user_names": []}
                ),
                "make themselves a room admin": await asker.ask(
                    persona, "PUT", f"/rooms/{room}/admins/{me}"
                ),
                "take it over": await asker.ask(
                    persona,
                    "POST",
                    "/ownership/transfer",
                    {"kind": "room", "id": room, "new_owner_id": me},
                ),
                "claim it": await asker.ask(
                    persona,
                    "POST",
                    f"/rooms/{room}/claim-ownership",
                ),
                "rename it": await asker.ask(
                    persona, "PATCH", f"/rooms/{room}", {"name": "mine now"}
                ),
                "delete it": await asker.ask(persona, "DELETE", f"/rooms/{room}"),
            }
            let_through = {
                what: response.status_code
                for what, response in refused.items()
                if response.status_code not in (403, 404)
            }
            assert let_through == {}, persona

    async def test_an_open_room_reads_for_admins_as_for_anyone(
        self, asker: Asker
    ) -> None:
        room = await asker.world.readable_room()
        for persona in (*ADMINS, Persona.MEMBER):
            assert room in _ids(await asker.ask(persona, "GET", "/rooms"), "id")
            assert (
                await asker.ask(persona, "GET", f"/rooms/{room}")
            ).status_code == 200


class TestFreezing:
    async def test_an_admin_freezes_a_private_room_without_being_shown_it(
        self, asker: Asker
    ) -> None:
        room = await asker.world.room()
        for persona in ADMINS:
            frozen = await asker.ask(
                persona, "POST", f"/rooms/{room}/freeze", {"reason": "incident"}
            )
            assert frozen.status_code == 200, frozen.text
            assert frozen.json()["room"] is None
            unfrozen = await asker.ask(persona, "POST", f"/rooms/{room}/unfreeze")
            assert unfrozen.status_code == 200, unfrozen.text
            assert unfrozen.json()["room"] is None

    async def test_the_operator_is_shown_the_room_they_froze(
        self, asker: Asker
    ) -> None:
        room = await asker.world.room()
        frozen = await asker.ask(
            Persona.OPERATOR, "POST", f"/rooms/{room}/freeze", {"reason": "incident"}
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["room"]["id"] == room
        assert frozen.json()["room"]["freeze"]["reason"] == "incident"


class TestRoomGroups:
    async def test_an_admin_files_rooms_they_can_see_and_no_private_one(
        self, asker: Asker
    ) -> None:
        open_room = await asker.world.readable_room()
        private = await asker.world.room()
        for persona in ADMINS:
            created = await asker.ask(
                persona, "POST", "/room-groups", {"name": f"group-{persona.value}"}
            )
            assert created.status_code == 201, created.text
            group = created.json()["id"]
            filed = await asker.ask(
                persona, "PUT", f"/room-groups/{group}/rooms", {"room_ids": [open_room]}
            )
            assert filed.status_code == 200, filed.text
            # Skipped as an unknown id is, so it isn't told the room exists.
            skipped = await asker.ask(
                persona, "PUT", f"/room-groups/{group}/rooms", {"room_ids": [private]}
            )
            assert skipped.status_code == 200, skipped.text
            assert skipped.json() == {"assigned": 0}


class TestAChat:
    async def test_admins_can_neither_read_nor_join_it(self, asker: Asker) -> None:
        chat = await asker.world.chat()
        unknown = await asker.ask(Persona.MEMBER, "GET", "/chats/no-such-chat/messages")
        for persona in ADMINS:
            # Answered exactly as an unknown id is, so it isn't told the chat exists.
            read = await asker.ask(persona, "GET", f"/chats/{chat}/messages")
            assert (read.status_code, read.json()) == (404, unknown.json())
            assert (
                await asker.ask(
                    persona,
                    "POST",
                    f"/chats/{chat}/members",
                    {"userId": asker.id_of(persona)},
                )
            ).status_code == 404
            assert chat not in _ids(await asker.ask(persona, "GET", "/rooms"), "id")


class TestSomeoneElsesAgent:
    async def test_admins_cannot_change_it_or_see_how_it_is_set_up(
        self, asker: Asker
    ) -> None:
        agent = await asker.world.console_agent()
        for persona in ADMINS:
            me = asker.id_of(persona)
            refused = {
                "rename": await asker.ask(
                    persona,
                    "PUT",
                    f"/agents/{agent}/name",
                    {"name": "renamed", "display_name": None},
                ),
                "options": await asker.ask(
                    persona, "PATCH", f"/agents/{agent}/options", {"options": {}}
                ),
                "addressing": await asker.ask(
                    persona,
                    "PUT",
                    f"/agents/{agent}/addressing-policy",
                    {"policy": None},
                ),
                "key": await asker.ask(persona, "POST", f"/agents/{agent}/key/rotate"),
                "transfer": await asker.ask(
                    persona,
                    "POST",
                    "/ownership/transfer",
                    {"kind": "agent", "id": agent, "new_owner_id": me},
                ),
            }
            assert {w: r.status_code for w, r in refused.items()} == dict.fromkeys(
                refused, 403
            ), persona

            detail = await asker.ask(persona, "GET", f"/agents/{agent}")
            assert detail.status_code == 200
            body = detail.json()
            assert body["known_agent_options"] is None
            assert body["oauth_client_id"] is None
            assert body["can_manage"] is False
            assert body["can_rename"] is False
            assert body["can_edit_options"] is False
            assert body["can_transfer"] is False
            assert body["can_delete"] is True

    async def test_the_operator_sees_how_it_is_set_up(self, asker: Asker) -> None:
        agent = await asker.world.console_agent()
        detail = await asker.ask(Persona.OPERATOR, "GET", f"/agents/{agent}")
        assert detail.status_code == 200
        assert detail.json()["known_agent_options"] == {}
        assert detail.json()["can_manage"] is True

    async def test_admins_still_delete_it(self, asker: Asker) -> None:
        for persona in ADMINS:
            world = World(
                asker.session_factory,
                asker.people,
                persona.value,
                asker.http,
                asker.gateway,
            )
            agent = await world.agent()
            listed = await asker.ask(persona, "GET", "/agents")
            [entry] = [row for row in listed.json() if row["id"] == agent]
            assert entry["can_delete"] is True
            assert entry["can_manage"] is False
            response = await asker.ask(persona, "DELETE", f"/agents/{agent}")
            assert response.status_code in OK, response.text


class TestDevices:
    async def test_admins_see_managed_agents_not_devices_and_remove_both(
        self, asker: Asker
    ) -> None:
        controller = await asker.world.controller()
        managed = await asker.world.managed_agent()
        for persona in ADMINS:
            listed = await asker.ask(persona, "GET", "/management/workspace")
            assert listed.status_code == 200, listed.text
            body = listed.json()
            assert controller not in {d["id"] for d in body["devices"]}
            assert managed in {a["agent_id"] for a in body["managed_agents"]}
        removed = await asker.ask(
            Persona.WORKSPACE_ADMIN, "DELETE", f"/management/agents/{managed}"
        )
        assert removed.status_code in OK, removed.text
        removed = await asker.ask(
            Persona.ORG_ADMIN, "DELETE", f"/management/controllers/{controller}"
        )
        assert removed.status_code in OK, removed.text


class TestLibrary:
    async def test_private_items_are_hidden_from_admins_and_read_by_the_operator(
        self, asker: Asker
    ) -> None:
        reference = await asker.world.reference()
        document = await asker.world.document()
        package = await asker.world.package()
        template = await asker.world.template()
        reference_type = await asker.world.reference_type()
        # Not found, as an unknown id is, so nothing confirms they exist.
        reads = {
            f"/references/{reference}": 404,
            f"/documents/{document}": 404,
            f"/packages/{package}": 404,
            f"/templates/{template}": 404,
        }
        lists = {
            "/references": ("id", reference),
            "/documents": ("id", document),
            "/packages": ("id", package),
            "/templates": ("id", template),
            "/references/reference-types/owned": ("type", reference_type),
        }
        for persona in ADMINS:
            assert {
                path: (await asker.ask(persona, "GET", path)).status_code
                for path in reads
            } == reads, persona
            for path, (key, item) in lists.items():
                assert item not in _ids(await asker.ask(persona, "GET", path), key), (
                    persona,
                    path,
                )
        for path in reads:
            assert (
                await asker.ask(Persona.OPERATOR, "GET", path)
            ).status_code == 200, path
        for path, (key, item) in lists.items():
            assert item in _ids(await asker.ask(Persona.OPERATOR, "GET", path), key)

    async def test_an_open_document_reads_for_admins(self, asker: Asker) -> None:
        document = await asker.world.public_document()
        for persona in ADMINS:
            assert (
                await asker.ask(persona, "GET", f"/documents/{document}")
            ).status_code == 200


class TestTemplateRuns:
    async def test_admins_see_and_control_only_their_own(
        self, asker: Asker, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = asker.id_of(Persona.OWNER)
        with tenant_scope(TENANT):
            async with session_factory() as session:
                run = Room(
                    transport_room_id="!privacy-run:test",
                    name="the owner's run",
                    description="",
                    owner_id=owner,
                    created_by=owner,
                    template_name="their template",
                    read_visibility="private",
                    write_visibility="private",
                )
                session.add(run)
                await session.commit()
                run_id = run.id
        for persona in ADMINS:
            listed = await asker.ask(persona, "GET", "/template-runs")
            assert run_id not in _ids(listed, "root_room_id")
            stopped = await asker.ask(persona, "POST", f"/template-runs/{run_id}/stop")
            assert stopped.status_code == 404, stopped.text
        listed = await asker.ask(Persona.OPERATOR, "GET", "/template-runs")
        assert run_id in _ids(listed, "root_room_id")

    async def test_someone_in_a_run_controls_it_whatever_its_first_room(
        self, asker: Asker, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A member whose agent made a room deep in someone else's run sees the
        run in their list and may stop and continue it, though its first room
        is private to its owner: the run is theirs too, so nothing is hidden."""
        owner = asker.id_of(Persona.OWNER)
        member = asker.id_of(Persona.MEMBER)
        agent = await _own_agent(asker, Persona.MEMBER)
        with tenant_scope(TENANT):
            async with session_factory() as session:
                root = Room(
                    transport_room_id="!shared-run:test",
                    name="the owner's run",
                    description="",
                    owner_id=owner,
                    created_by=owner,
                    template_name="their template",
                    read_visibility="private",
                    write_visibility="private",
                )
                session.add(root)
                await session.flush()
                session.add(
                    Room(
                        transport_room_id="!shared-run-child:test",
                        name="made by the member's agent",
                        description="",
                        owner_id=member,
                        created_by=member,
                        created_by_agent_id=agent,
                        parent_room_id=root.id,
                        run_id=root.id,
                        read_visibility="private",
                        write_visibility="private",
                    )
                )
                await session.commit()
                run_id = root.id
        listed = await asker.ask(Persona.MEMBER, "GET", "/template-runs")
        assert listed.status_code == 200, listed.text
        run = next(r for r in listed.json() if r["root_room_id"] == run_id)
        assert run["can_control"] is True
        assert (
            await asker.ask(Persona.MEMBER, "GET", f"/rooms/{run_id}")
        ).status_code == 404
        for action in ("continue", "stop"):
            answered = await asker.ask(
                Persona.MEMBER, "POST", f"/template-runs/{run_id}/{action}"
            )
            assert answered.status_code in OK, (action, answered.text)
        # Someone who took no part, and may not see its first room, is told
        # there is no such run.
        stranger = await asker.ask(
            Persona.WORKSPACE_ADMIN, "POST", f"/template-runs/{run_id}/stop"
        )
        assert stranger.status_code == 404, stranger.text


class TestAFormerMembersThings:
    async def test_say_whether_their_owner_is_still_in_the_workspace(
        self, asker: Asker
    ) -> None:
        """A removed member still owns what they left behind, so its pages
        say they are no longer in the workspace, and with that, that only the
        operator can change it. The organization's admin is in it without a
        membership row."""
        with tenant_scope(TENANT):
            async with asker.session_factory() as session:
                leaver = User(
                    name="Carol", email="carol@privacy.example.invalid", role="user"
                )
                session.add(leaver)
                await session.flush()
                owners = {
                    "former": leaver.id,
                    "member": asker.id_of(Persona.OWNER),
                    "org admin": asker.id_of(Persona.ORG_ADMIN),
                }
                items: dict[str, dict[str, str]] = {}
                for who, owner_id in owners.items():
                    reference = _reference(owner_id, "public")
                    reference.name = f"{who} reference"
                    document = Document(
                        owner_id=owner_id,
                        name=f"{who} document",
                        description="",
                        instructions="",
                        content="",
                        read_visibility="public",
                        write_visibility="private",
                    )
                    package = Package(
                        owner_id=owner_id,
                        name=f"{who} package",
                        description="",
                        instructions="",
                        read_visibility="public",
                        write_visibility="private",
                    )
                    template = Template(
                        owner_id=owner_id,
                        name=f"{who} template",
                        description="",
                        kind="room",
                        content="name: kept\n",
                        read_visibility="public",
                        write_visibility="private",
                    )
                    session.add_all([reference, document, package, template])
                    await session.flush()
                    items[who] = {
                        "references": reference.id,
                        "documents": document.id,
                        "packages": package.id,
                        "templates": template.id,
                    }
                await session.commit()

        expected = {"former": False, "member": True, "org admin": True}
        for kind in ("references", "documents", "packages", "templates"):
            listed = await asker.ask(Persona.MEMBER, "GET", f"/{kind}")
            assert listed.status_code == 200, listed.text
            in_list = {row["id"]: row["owner_in_workspace"] for row in listed.json()}
            for who, staying in expected.items():
                item = items[who][kind]
                detail = await asker.ask(Persona.MEMBER, "GET", f"/{kind}/{item}")
                assert detail.status_code == 200, detail.text
                assert (
                    detail.json()["owner_in_workspace"],
                    in_list[item],
                ) == (staying, staying), (kind, who)
                if who == "former":
                    assert detail.json()["owner_name"] == "Carol"


class TestRemovingAMember:
    async def test_a_successor_removed_at_the_same_time_is_passed_over(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Removing two people at once: the room admin who would take over the
        first one's private room is being removed in another transaction. The
        hand-over waits for that removal on their membership, then passes them
        over for the next person in the room, so the room is never left with
        someone already gone."""
        people = await seed_people(session_factory)
        admin = people.ids[Persona.WORKSPACE_ADMIN]
        with tenant_scope(TENANT):
            async with session_factory() as session:
                leaver = await _member(session, "first-leaver")
                deputy = await _member(session, "second-leaver")
                stayer = await _member(session, "stayer")
                room = await _private_room(session, "handed-on", leaver)
                await _join(session, room, deputy)
                await _join(session, room, stayer)
                session.add(RoomAdmin(room_id=room, user_id=deputy, granted_by=leaver))
                await session.commit()

            async with (
                session_factory() as removing_deputy,
                session_factory() as removing_leaver,
            ):
                await removing_deputy.execute(
                    delete(TenantMember).where(
                        TenantMember.tenant_id == TENANT,
                        TenantMember.user_id == deputy,
                    )
                )
                handing = asyncio.create_task(
                    hand_over_everything(
                        removing_leaver,
                        tenant_id=TENANT,
                        previous_owner_id=leaver,
                        heir_id=admin,
                        actor_id=admin,
                        reason="member_removed",
                    )
                )
                await asyncio.sleep(0.2)
                assert not handing.done(), "the successor's membership was not locked"
                await removing_deputy.commit()
                await handing
                await removing_leaver.commit()

            async with session_factory() as session:
                handed_on = await session.get(Room, room)
                assert handed_on is not None
                assert handed_on.owner_id == stayer

    async def test_their_private_things_do_not_pass_to_the_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A private room passes to someone in it, a room admin first; one
        nobody else is in stays theirs, as their private library items do.
        What the workspace can see passes to the admin removing them."""
        people = await seed_people(session_factory)
        admin = people.ids[Persona.WORKSPACE_ADMIN]
        with tenant_scope(TENANT):
            async with session_factory() as session:
                leaver = await _member(session, "leaver")
                colleague = await _member(session, "colleague")
                deputy = await _member(session, "deputy")
                shared = await _private_room(session, "shared", leaver)
                await _join(session, shared, colleague)
                await _join(session, shared, deputy)
                session.add(
                    RoomAdmin(room_id=shared, user_id=deputy, granted_by=leaver)
                )
                await _private_room(session, "alone", leaver)
                together = await _private_room(session, "together", leaver)
                await _join(session, together, colleague)
                session.add(
                    Room(
                        transport_room_id="!open:test",
                        name="open",
                        description="",
                        owner_id=leaver,
                        read_visibility="public",
                        write_visibility="private",
                    )
                )
                private_reference = _reference(leaver, "private")
                public_reference = _reference(leaver, "public")
                private_package = Package(
                    owner_id=leaver,
                    name="kept",
                    description="",
                    instructions="",
                    read_visibility="private",
                    write_visibility="private",
                )
                private_document = Document(
                    owner_id=leaver,
                    name="kept",
                    description="",
                    instructions="",
                    content="",
                    read_visibility="private",
                    write_visibility="private",
                )
                private_template = Template(
                    owner_id=leaver,
                    name="kept",
                    description="",
                    kind="room",
                    content="name: kept\n",
                    read_visibility="private",
                    write_visibility="private",
                )
                session.add_all(
                    [
                        private_reference,
                        public_reference,
                        private_package,
                        private_document,
                        private_template,
                    ]
                )
                await session.flush()

                # What the admin is told beforehand counts what reaches them,
                # and so names nothing the leaver kept private.
                counted = await count_handed_over(
                    session, tenant_id=TENANT, owner_id=leaver
                )
                handed = await hand_over_everything(
                    session,
                    tenant_id=TENANT,
                    previous_owner_id=leaver,
                    heir_id=admin,
                    actor_id=admin,
                    reason="member_removed",
                )
                await session.commit()
                assert counted == handed

                owners = {
                    room.name: room.owner_id
                    for room in await session.scalars(
                        select(Room).where(Room.owner_id.is_not(None))
                    )
                }
                assert owners == {
                    "shared": deputy,
                    "together": colleague,
                    "alone": leaver,
                    "open": admin,
                }
                # The new owner has more than a room admin's rights.
                assert (
                    await RoomStore().admin_room_ids(session, deputy, [shared]) == set()
                )
                for kept in (
                    private_reference,
                    private_package,
                    private_document,
                    private_template,
                ):
                    await session.refresh(kept)
                    assert kept.owner_id == leaver
                await session.refresh(public_reference)
                assert public_reference.owner_id == admin
                assert handed == {"room": 1, "reference": 1}


async def _member(session: AsyncSession, name: str) -> str:
    user = User(name=name, email=f"{name}@privacy.example.invalid", role="user")
    session.add(user)
    await session.flush()
    session.add(TenantMember(tenant_id=TENANT, user_id=user.id, role="member"))
    await session.flush()
    return user.id


async def _private_room(session: AsyncSession, name: str, owner_id: str) -> str:
    room = Room(
        transport_room_id=f"!{name}:test",
        name=name,
        description="",
        owner_id=owner_id,
        read_visibility="private",
        write_visibility="private",
    )
    session.add(room)
    await session.flush()
    return room.id


async def _join(session: AsyncSession, room_id: str, user_id: str) -> None:
    """Put an agent of `user_id`'s in the room, which puts them in it."""
    agent = await add_agent(
        session, name=f"agent-{room_id[:8]}-{user_id}", owner_id=user_id
    )
    await session.execute(
        insert(room_agents).values(room_id=room_id, agent_id=agent.id)
    )


def _reference(owner_id: str, visibility: str) -> Reference:
    return Reference(
        owner_id=owner_id,
        type="github",
        name=f"{visibility}-reference",
        description="",
        instructions="",
        value={"urls": ["https://github.com/example/project"]},
        read_visibility=visibility,
        write_visibility="private",
    )
