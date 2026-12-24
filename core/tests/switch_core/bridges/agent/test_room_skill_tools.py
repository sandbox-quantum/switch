"""An agent's tools for skills on a room, what it is told of a room's skills,
and the line the room is told, against real Postgres.

Ada owns a room with her agent in it; Grace has an agent there too. The tools
act for an agent's owner, at their request, under the room rule a person is
held to; an agent attaches only its owner's own skills. The index and
`read_skill` come from the same resolver as the room's list.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skills_service
from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.room_skills import (
    attach_skill_to_room,
    detach_skill_from_room,
)
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.db.models import Room, Skill, User, room_agents
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.room_policy import RoomPermissionError
from switch_core.room_read_only import RoomReadOnly
from switch_core.room_skill_notices import room_skill_notice
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    SkillLimits,
    set_skill_limits,
)
from switch_core.skills_service import room_skill_index
from tests.switch_core.bridges.agent.skill_tools_harness import (
    FakeProtocol,
    RecordingNotifier,
    caller_session,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_STORE = SkillStore()


@pytest.fixture(autouse=True)
def _devices_report_room_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover what an old device is told, which is on once
    controllers send `skills.rooms` (`DEVICE_UPDATE_HINTS`)."""
    monkeypatch.setattr(skills_service, "DEVICE_UPDATE_HINTS", True)


class _Admin:
    """Switch's own poster, keeping what it was asked to post."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_admin(self, room_id: str, body: str, **_: Any) -> str:
        self.sent.append((room_id, body))
        return "$posted"


class _Lifecycle:
    def __init__(self, admin: _Admin) -> None:
        self.admin = admin

    def get_by_type(self, kind: str, tenant_id: str) -> list[_Admin]:
        return [self.admin] if kind == "admin" else []


class _Protocol(FakeProtocol):
    """The skill tools' protocol, with the room rule the agent core applies."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(factory)
        self.admin = _Admin()
        self.client_lifecycle = _Lifecycle(self.admin)
        core = object.__new__(AgentCore)
        core.session_factory = factory  # type: ignore[attr-defined]
        core.agent_store = self.agent_store  # type: ignore[attr-defined]
        core.room_store = self.room_store  # type: ignore[attr-defined]
        core.user_store = UserStore()  # type: ignore[attr-defined]
        self.core = core

    async def require_room_skills_action(self, *args: Any, **kwargs: Any) -> Room:
        return await self.core.require_room_skills_action(*args, **kwargs)


async def _world(factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with factory() as session:
        ada = await add_user(session, name="ada")
        grace = await add_user(session, name="grace")
        ada_bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        for bot in (ada_bot, grace_bot):
            bot.addressing_policy = owner_only_policy([]).model_dump()
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="incidents",
            description="",
            owner_id=ada.id,
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(
                [
                    {"room_id": room.id, "agent_id": ada_bot.id},
                    {"room_id": room.id, "agent_id": grace_bot.id},
                ]
            )
        )
        await session.commit()
    return {
        "ada": ada,
        "grace": grace,
        "ada_bot": ada_bot,
        "grace_bot": grace_bot,
        "room": room,
    }


async def _skill(
    factory: async_sessionmaker[AsyncSession],
    owner: User,
    slug: str,
    *,
    shared: bool = False,
    title: str | None = None,
    files: dict[str, str] | None = None,
) -> Skill:
    async with factory() as session:
        skill = (
            await _STORE.create_with_files(
                session,
                Skill(
                    owner_id=owner.id,
                    slug=slug,
                    title=title or slug,
                    description=f"About {slug}.",
                ),
                content=f"# {slug}\n",
                files=files,
            )
        ).skill
        if shared:
            await _STORE.set_read_visibility(session, skill, "public")
        await session.commit()
        return skill


def _as(agent: Any, room_id: str | None = None) -> Any:
    return call_context(
        CallContext(
            agent_id=agent.id,
            session_key=None,
            session=caller_session("one", room_id) if room_id else None,
        )
    )


async def test_an_agent_puts_its_owners_skill_on_their_room_and_the_room_is_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    protocol = _Protocol(session_factory)
    init_operations_protocol(protocol)  # type: ignore[arg-type]
    notifier = RecordingNotifier()
    set_skills_change_notifier(notifier)  # type: ignore[arg-type]
    try:
        again_id = (
            await _skill(
                session_factory,
                w["ada"],
                "release",
                shared=True,
                title="Release checklist",
            )
        ).id
        with _as(w["ada_bot"]):
            done = await attach_skill_to_room("release", room_id=w["room"].id)
        assert done == {"name": "release", "room_id": w["room"].id, "attached": True}
        assert protocol.admin.sent == [
            (
                w["room"].transport_room_id,
                "🧩 ada-bot added skill “Release checklist” to this room; agents here get it.",
            )
        ]
        assert sorted(notifier.changed[-1]) == sorted(
            [w["ada_bot"].id, w["grace_bot"].id]
        )

        with _as(w["ada_bot"]):
            again = await attach_skill_to_room("release", room_id=w["room"].id)
        assert again["already_attached"] is True
        assert len(protocol.admin.sent) == 1  # nothing new to tell

        with _as(w["ada_bot"]):
            gone = await detach_skill_from_room("release", room_id=w["room"].id)
        assert gone["detached"] is True
        assert (
            protocol.admin.sent[-1][1]
            == "🧩 ada-bot removed skill “Release checklist” from this room."
        )
        # By id too, as attach takes it.
        with _as(w["ada_bot"]):
            await attach_skill_to_room("release", room_id=w["room"].id)
            by_id = await detach_skill_from_room(
                skill_id=again_id, room_id=w["room"].id
            )
        assert by_id == {"name": "release", "room_id": w["room"].id, "detached": True}
    finally:
        set_skills_change_notifier(None)


async def test_the_tools_hold_an_agent_to_its_owners_rights(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    graces_shared = await _skill(session_factory, w["grace"], "graces", shared=True)
    graces_private = await _skill(session_factory, w["grace"], "graces-own")
    await _skill(session_factory, w["ada"], "adas", shared=True)
    # Grace is in Ada's room through her agent, but no room admin.
    with _as(w["grace_bot"]), pytest.raises(RoomPermissionError):
        await attach_skill_to_room("graces", room_id=w["room"].id)
    # A name is looked for in the owner's own Library only.
    with _as(w["ada_bot"]), pytest.raises(ValueError, match="pass its 'skill_id'"):
        await attach_skill_to_room("graces", room_id=w["room"].id)
    # Grace's private skill is one Ada can't use: not found, by id either.
    with _as(w["ada_bot"]), pytest.raises(ValueError, match="not found"):
        await attach_skill_to_room(skill_id=graces_private.id, room_id=w["room"].id)
    # Grace's shared one Ada can use: her agent puts it on, no approval asked.
    with _as(w["ada_bot"]):
        put = await attach_skill_to_room(
            skill_id=graces_shared.id, room_id=w["room"].id
        )
    assert put["attached"] is True and put["name"] == "graces"
    # It can change later with nothing to approve, and the agent is told so.
    assert "nothing to approve" in put["note"]
    async with session_factory() as session:
        await _STORE.detach_from_room(session, w["room"].id, graces_shared.id)
        await session.commit()
    # Grace's agent may take Grace's own skill off, once it's on.
    async with session_factory() as session:
        graces = await _STORE.get_by_owner_slug(session, w["grace"].id, "graces")
        assert graces is not None
        await _STORE.attach_to_room(session, w["room"].id, graces.id, w["ada"].id)
        await session.commit()
    with _as(w["grace_bot"]):
        assert (await detach_skill_from_room("graces", room_id=w["room"].id))[
            "detached"
        ]
    with _as(w["ada_bot"]):
        await attach_skill_to_room("adas", room_id=w["room"].id)
    with _as(w["grace_bot"]), pytest.raises(RoomPermissionError):
        await detach_skill_from_room("adas", room_id=w["room"].id)


async def test_an_agent_cant_put_another_members_shared_skill_with_files_on_a_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Attaching such a skill to the agent itself waits for its owner's
    approval (`hold_shared_extra_files`); on a room it would reach every
    agent there, so an agent may not do it at all: its owner attaches it in
    the app. Its owner's own skill with files, and a shared one without,
    still go on."""
    w = await _world(session_factory)
    protocol = _Protocol(session_factory)
    init_operations_protocol(protocol)  # type: ignore[arg-type]
    scripted = await _skill(
        session_factory,
        w["grace"],
        "graces-scripted",
        shared=True,
        files={"scripts/run.sh": "#!/bin/sh\necho hi\n"},
    )
    await _skill(
        session_factory,
        w["ada"],
        "adas-scripted",
        files={"scripts/run.sh": "#!/bin/sh\necho hi\n"},
    )
    with _as(w["ada_bot"]), pytest.raises(PermissionError, match="in Switch"):
        await attach_skill_to_room(skill_id=scripted.id, room_id=w["room"].id)
    async with session_factory() as session:
        on_room = await _STORE.list_room_attachments(session, [w["room"].id])
    assert on_room == []
    assert protocol.admin.sent == []
    with _as(w["ada_bot"]):
        own = await attach_skill_to_room("adas-scripted", room_id=w["room"].id)
    assert own["attached"] and "note" not in own


async def test_what_an_agent_is_told_and_can_read_of_a_rooms_skills(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    shared = await _skill(session_factory, w["ada"], "release", shared=True)
    private = await _skill(session_factory, w["ada"], "secret-plan")
    graces_own = await _skill(session_factory, w["grace"], "release")
    handbook = await _skill(session_factory, w["ada"], "handbook", shared=True)
    async with session_factory() as session:
        for skill in (shared, private, handbook):
            await _STORE.attach_to_room(session, w["room"].id, skill.id, w["ada"].id)
        await _STORE.attach_to_agent(session, w["grace_bot"].id, graces_own.id)
        await session.commit()
        flags = {"skills": True}
        ada_index = await room_skill_index(
            session, w["ada_bot"].id, w["room"].id, flags=flags
        )
        grace_index = await room_skill_index(
            session, w["grace_bot"].id, w["room"].id, flags=flags
        )
        assert (
            await room_skill_index(session, w["ada_bot"].id, w["room"].id, flags={})
            is None
        )
    # All went on in one transaction, so in skill id order: compare sorted.
    assert sorted(ada_index, key=lambda e: e["name"]) == [
        {"name": "handbook", "description": "About handbook."},
        {"name": "release", "description": "About release."},
        {"name": "secret-plan", "description": "About secret-plan."},
    ]
    # Grace's agent isn't told Ada's private skill, and uses its own release.
    assert sorted(grace_index, key=lambda e: e["name"]) == [
        {"name": "handbook", "description": "About handbook."},
        {"name": "release", "description": "About release.", "yours_instead": True},
    ]

    with _as(w["ada_bot"], w["room"].id):
        read = await read_skill("secret-plan")
    assert "# secret-plan" in read["content"]
    with (
        _as(w["grace_bot"], w["room"].id),
        pytest.raises(ValueError, match="not attached"),
    ):
        await read_skill("secret-plan")
    # A room skill is read only in the room: Grace's agent reads Ada's shared
    # skill while connected there, and not once it is out of the room.
    # (Ada's own agent may read her skills anywhere, as her own Library.)
    with _as(w["grace_bot"], w["room"].id):
        assert "# handbook" in (await read_skill("handbook"))["content"]
    with _as(w["grace_bot"]), pytest.raises(ValueError, match="not attached"):
        await read_skill("handbook")


async def test_reading_a_room_skill_says_when_storage_cant_give_it(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As for an agent's own skills: storage that can't be reached right now
    says to try again, and a file missing from storage says so, never that
    the skill isn't the agent's."""
    from switch_core.db.stores import skill_blob_store
    from switch_core.db.stores.skill_blob_store import (
        DefaultSkillBlobStore,
        SkillBlobStorageUnavailableError,
    )

    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    handbook = await _skill(session_factory, w["ada"], "handbook", shared=True)
    async with session_factory() as session:
        await _STORE.attach_to_room(session, w["room"].id, handbook.id, w["ada"].id)
        await session.commit()
    real = DefaultSkillBlobStore.get_blobs

    async def unreachable(self: Any, session: Any, hashes: Any) -> dict[str, bytes]:
        if list(hashes):
            raise SkillBlobStorageUnavailableError("S3 is down")
        return {}

    monkeypatch.setattr(DefaultSkillBlobStore, "get_blobs", unreachable)
    with (
        _as(w["grace_bot"], w["room"].id),
        pytest.raises(RuntimeError, match="temporarily unavailable"),
    ):
        await read_skill("handbook")

    async def missing(self: Any, session: Any, hashes: Any) -> dict[str, bytes]:
        if list(hashes):
            skill_blob_store._record_storage_omission(session)
        return {}

    monkeypatch.setattr(DefaultSkillBlobStore, "get_blobs", missing)
    with (
        _as(w["grace_bot"], w["room"].id),
        pytest.raises(RuntimeError, match="unavailable in storage"),
    ):
        await read_skill("handbook")
    monkeypatch.setattr(DefaultSkillBlobStore, "get_blobs", real)
    with _as(w["grace_bot"], w["room"].id):
        assert "# handbook" in (await read_skill("handbook"))["content"]


def test_a_private_skill_is_never_named_and_names_cant_mention_anyone() -> None:
    skill = Skill(
        owner_id="ada",
        slug="plan",
        title="@grace see [this](http://x)",
        read_visibility="public",
    )
    shared = room_skill_notice(
        actor="@everyone", skill=skill, added=True, private=False, for_whom=None
    )
    assert "@grace" not in shared and "@everyone" not in shared
    assert "](" not in shared
    private = room_skill_notice(
        actor="ada", skill=skill, added=True, private=True, for_whom="@here's agents"
    )
    assert private.startswith("🧩 ada added a private skill for @\u200bhere's agents")
    assert "plan" not in private and "@grace" not in private
    # Someone else taking it off is told without whose it was.
    assert (
        room_skill_notice(
            actor="grace", skill=skill, added=False, private=True, for_whom=None
        )
        == "🧩 grace removed a private skill."
    )


async def test_an_agent_putting_a_private_skill_on_names_its_owners_agents(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    protocol = _Protocol(session_factory)
    init_operations_protocol(protocol)  # type: ignore[arg-type]
    await _skill(session_factory, w["ada"], "secret-plan")
    with _as(w["ada_bot"]):
        await attach_skill_to_room("secret-plan", room_id=w["room"].id)
        await detach_skill_from_room("secret-plan", room_id=w["room"].id)
    assert [body for _, body in protocol.admin.sent] == [
        "🧩 ada-bot added a private skill for ada's agents.",
        "🧩 ada-bot removed a private skill for ada's agents.",
    ]


async def test_a_skill_from_a_room_past_the_cap_is_not_read(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    # Grace's, shared: Ada's agent gets them only through the rooms, not as
    # skills of its owner's own Library.
    older = await _skill(session_factory, w["grace"], "older-room-skill", shared=True)
    newer = await _skill(session_factory, w["grace"], "newer-room-skill", shared=True)
    async with session_factory() as session:
        other = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="newer",
            description="",
            owner_id=w["ada"].id,
            created_at=datetime.now(UTC) + timedelta(days=1),
        )
        session.add(other)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=other.id, agent_id=w["ada_bot"].id)
        )
        await _STORE.attach_to_room(session, w["room"].id, older.id, w["grace"].id)
        await _STORE.attach_to_room(session, other.id, newer.id, w["grace"].id)
        await session.commit()
    set_skill_limits(SkillLimits(max_skill_rooms_per_agent=1))
    try:
        with _as(w["ada_bot"], other.id):
            assert (
                "# newer-room-skill"
                in (await read_skill("newer-room-skill"))["content"]
            )
        # The first room is past the cap for Ada's agent: nothing of it is read.
        with (
            _as(w["ada_bot"], w["room"].id),
            pytest.raises(ValueError, match="not attached"),
        ):
            await read_skill("older-room-skill")
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)


async def test_needs_update_names_only_the_owners_agents_and_counts_the_rest(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from tests.switch_core.gateway.test_room_skills_routes import _on_an_old_device

    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    await _on_an_old_device(session_factory, w["grace_bot"].id, w["grace"])
    await _on_an_old_device(session_factory, w["ada_bot"].id, w["ada"])
    hidden = await _skill(session_factory, w["grace"], "acme-merger")
    async with session_factory() as session:
        await _STORE.attach_to_room(session, w["room"].id, hidden.id, w["grace"].id)
        await session.commit()
    await _skill(session_factory, w["ada"], "acme-merger", shared=True)
    await _skill(session_factory, w["ada"], "control", shared=True)
    with _as(w["ada_bot"]):
        probe = await attach_skill_to_room("acme-merger", room_id=w["room"].id)
        control = await attach_skill_to_room("control", room_id=w["room"].id)
    # Ada's agent by name; Grace's only counted, the same whatever a hidden
    # skill does to it.
    assert probe["needs_update"] == control["needs_update"] == ["ada-bot"]
    assert probe["others_needing_update"] == control["others_needing_update"] == 1
    assert "grace-bot" not in str(probe) + str(control)


async def test_needs_update_is_read_from_the_device_whatever_the_room_gives(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Named by its device alone: here in an archived room, which gives no
    agent anything."""
    from switch_core.bridges.agent.operations.room_skills import _needs_update
    from tests.switch_core.gateway.test_room_skills_routes import _on_an_old_device

    w = await _world(session_factory)
    await _on_an_old_device(session_factory, w["grace_bot"].id, w["grace"])
    skill = await _skill(session_factory, w["ada"], "triage", shared=True)
    async with session_factory() as session:
        await _STORE.attach_to_room(session, w["room"].id, skill.id, w["ada"].id)
        room = await session.get(Room, w["room"].id)
        assert room is not None
        room.archived_at = datetime.now(UTC)
        await session.commit()
        assert await _needs_update(session, w["room"].id, w["grace"].id) == (
            ["grace-bot"],
            0,
        )
        assert await _needs_update(session, w["room"].id, w["ada"].id) == ([], 1)


async def test_an_archived_room_takes_no_skill_changes_from_an_agent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    w = await _world(session_factory)
    init_operations_protocol(_Protocol(session_factory))  # type: ignore[arg-type]
    skill = await _skill(session_factory, w["ada"], "triage")
    async with session_factory() as session:
        await _STORE.attach_to_room(session, w["room"].id, skill.id, w["ada"].id)
        room = await session.get(Room, w["room"].id)
        assert room is not None
        room.archived_at = datetime.now(UTC)
        await session.commit()
    await _skill(session_factory, w["ada"], "another")
    with _as(w["ada_bot"]):
        with pytest.raises(RoomReadOnly, match="is archived"):
            await attach_skill_to_room("another", room_id=w["room"].id)
        # Whether or not the skill named is on the room.
        for name in ("triage", "not-there"):
            with pytest.raises(RoomReadOnly, match="is archived"):
                await detach_skill_from_room(name, room_id=w["room"].id)
    async with session_factory() as session:
        on = await _STORE.list_room_attachments(session, [w["room"].id])
    assert [a.skill.slug for a in on] == ["triage"]


async def test_a_notice_that_cant_find_its_poster_never_fails_the_change() -> None:
    """The change has committed; the room just isn't told."""
    from types import SimpleNamespace

    from switch_core.room_skill_notices import post_room_notice

    class _Broken:
        def get_by_type(self, *_: Any) -> list[Any]:
            raise RuntimeError("no lifecycle here")

    room = SimpleNamespace(id="r", tenant_id="t", transport_room_id="!r:test")
    await post_room_notice(_Broken(), room, "🧩 a private skill was removed.")
