"""Tests for PR 2a: owner-only agent MCP skill tools (`list_skills`, `save_skill`,
`attach_skill`, `detach_skill`) and `read_skill` flag-off behavior."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import (
    owner_and_owner_agents_policy,
    owner_only_policy,
)
from switch_core.bridges.agent.operations.agent_management import (
    WORKSPACE_NOT_ENABLED_MESSAGE,
    disable_agent_management,
    enable_agent_management,
)
from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    CallerSession,
    call_context,
)
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import (
    attach_skill,
    detach_skill,
    list_skills,
    read_skill,
    save_skill,
)
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    AgentController,
    AgentDefinition,
    AgentSessionActivityItem,
    AuditEvent,
    Client,
    Message,
    Room,
    Skill,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    SkillLimits,
    set_skill_limits,
)
from switch_core.skill_object_client import (
    InMemoryObjectClient,
    ObjectStorageUnavailableError,
)
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.skills_service import (
    attach_skill_to_agent_checked,
    set_skills_change_notifier,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()


class _RecordingNotifier:
    def __init__(self) -> None:
        self.changed: list[list[str]] = []
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        del session, tenant_id
        self.changed.append(list(agent_ids))
        return {aid: 2 for aid in agent_ids}

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        del tenant_id
        self.nudged.append(dict(revisions))


class _FakeProtocol:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        skills_on: bool = True,
    ) -> None:
        self.session_factory = session_factory
        self.config = SimpleNamespace(feature_flags={"skills": skills_on})
        self.agent_store = AgentStore()
        self.room_store = RoomStore()


async def _add_member_client(session: AsyncSession, user: User) -> str:
    mxid = f"@member-{user.name}-{secrets.token_hex(3)}:test"
    session.add(
        Client(
            type="member",
            transport_user_id=mxid,
            display_name=user.name,
            user_id=user.id,
        )
    )
    await session.flush()
    return mxid


async def _add_room_message(session: AsyncSession, room_id: str, sender: str) -> str:
    event_id = f"$evt-{secrets.token_hex(6)}"
    await MessageStore().create(
        session,
        Message(
            room_id=room_id,
            transport_event_id=event_id,
            sender_id=sender,
            event_type="m.room.message",
            msgtype="m.text",
            body="manage skills",
            content={"msgtype": "m.text", "body": "manage skills"},
        ),
        [],
    )
    return event_id


async def _add_turn_under_way(
    session: AsyncSession,
    *,
    agent_id: str,
    session_id: str,
    room_id: str,
    message_id: str,
    turn_id: str = "turn-1",
    status: str = "running",
    updated_at: datetime | None = None,
) -> None:
    session.add(
        AgentSessionActivityItem(
            tenant_id=require_tenant_id(),
            agent_id=agent_id,
            session_id=session_id,
            turn_id=turn_id,
            item_id="turn",
            kind="turn",
            revision=1,
            status=status,
            title="",
            text="",
            room_id=room_id,
            message_id=message_id,
            delivery=None,
            occurred_at=datetime.now(UTC),
        )
    )
    await session.flush()
    if updated_at is not None:
        await session.execute(
            update(AgentSessionActivityItem)
            .where(
                AgentSessionActivityItem.agent_id == agent_id,
                AgentSessionActivityItem.session_id == session_id,
                AgentSessionActivityItem.turn_id == turn_id,
            )
            .values(updated_at=updated_at)
        )
        await session.flush()


def _caller_session(session_id: str, room_id: str) -> CallerSession:
    return CallerSession(
        id=session_id,
        host_id="host-1",
        epoch="e1",
        room_id=room_id,
        placed_by_controller=False,
    )


async def _seed_owner_agents(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_name: str,
) -> tuple[User, Any, Any]:
    async with session_factory() as session:
        owner = await add_user(session, name=owner_name)
        mgr = await add_agent(
            session,
            name=f"{owner_name}-mgr",
            owner_id=owner.id,
            display_name="Manager Bot",
        )
        mgr.addressing_policy = owner_only_policy([]).model_dump()
        mgr.can_manage_agents = True
        peer = await add_agent(session, name=f"{owner_name}-peer", owner_id=owner.id)
        peer.addressing_policy = owner_only_policy([]).model_dump()
        for a in (mgr, peer):
            session.add(
                AgentDefinition(
                    tenant_id=require_tenant_id(),
                    agent_id=a.id,
                    owner_id=owner.id,
                    controller_id=None,
                    revision=1,
                    desired_state="running",
                    definition={"provider": "claude", "instructions": "Helpful."},
                )
            )
        await session.commit()
    return owner, mgr, peer


async def test_save_skill_creates_multifile_skill_with_runnable_script_and_audit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _owner, mgr, _peer = await _seed_owner_agents(session_factory, owner_name="s-save")
    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
        saved = await save_skill(
            name="release-guide",
            title="Release Guide",
            description="How to cut a release.",
            content="# Release Guide\nRun tests first.\n",
            files={
                "references/steps.md": "1. Tag\n2. Push\n",
                "scripts/check.sh": "#!/usr/bin/env bash\necho ok\n",
            },
        )
        assert saved["created"] is True
        assert saved["name"] == "release-guide"
        assert saved["file_count"] == 3
        assert "trust_status" not in saved

    async with session_factory() as session:
        audits = list(
            (
                await session.scalars(
                    select(AuditEvent).where(
                        AuditEvent.target_type == "skill",
                        AuditEvent.target_id == saved["id"],
                    )
                )
            ).all()
        )
        assert {a.action for a in audits} == {AuditAction.SKILL_SAVED_BY_AGENT}


async def test_list_skills_returns_attached_and_owner_library(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _owner, mgr, _peer = await _seed_owner_agents(session_factory, owner_name="s-list")
    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
        await save_skill(
            name="release-guide",
            title="Release Guide",
            description="How to cut a release.",
            content="# Release Guide\nRun tests first.\n",
        )
        listed = await list_skills()
        assert listed["library_visible"] is True
        assert [s["name"] for s in listed["library"]] == ["release-guide"]
        assert listed["attached"] == []


async def test_attach_and_detach_self_and_managed_peer(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    enable_agent_management(object())  # type: ignore[arg-type]
    try:
        _owner, mgr, peer = await _seed_owner_agents(
            session_factory, owner_name="s-attach"
        )
        init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            saved = await save_skill(
                name="release-guide",
                content="# Release Guide\nRun tests first.\n",
            )
            att_self = await attach_skill("release-guide")
            assert att_self["attached"] is True
            assert att_self["agent_id"] == mgr.id

            again = await attach_skill("release-guide")
            assert again["attached"] is True
            assert again["already_attached"] is True

            att_peer = await attach_skill("release-guide", agent_name=peer.name)
            assert att_peer["attached"] is True
            assert att_peer["agent_id"] == peer.id

            det_peer = await detach_skill("release-guide", agent_name=peer.name)
            assert det_peer["attached"] is False

        async with session_factory() as session:
            audits = list(
                (
                    await session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.target_type == "skill",
                            AuditEvent.target_id == saved["id"],
                        )
                    )
                ).all()
            )
            actions = {a.action for a in audits}
            assert AuditAction.SKILL_ATTACHED_BY_AGENT in actions
            assert AuditAction.SKILL_DETACHED_BY_AGENT in actions
    finally:
        disable_agent_management()
        set_skills_change_notifier(None)


async def test_save_skill_edit_notifies_attached_agents_and_read_skill_sees_update(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    enable_agent_management(object())  # type: ignore[arg-type]
    try:
        _owner, mgr, peer = await _seed_owner_agents(
            session_factory, owner_name="s-edit"
        )
        init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            await save_skill(
                name="release-guide",
                content="# Release Guide\nRun tests first.\n",
                files={"scripts/check.sh": "#!/usr/bin/env bash\necho ok\n"},
            )
            await attach_skill("release-guide")
            await attach_skill("release-guide", agent_name=peer.name)

            notifier.changed.clear()
            notifier.nudged.clear()
            updated = await save_skill(
                name="release-guide",
                content="# Release Guide v2\nRun tests and lint.\n",
            )
            assert updated["created"] is False
            assert set(notifier.changed[-1]) == {mgr.id, peer.id}
            assert notifier.nudged

            main = await read_skill("release-guide")
            assert "Run tests and lint." in main["content"]
            script = await read_skill("release-guide", "scripts/check.sh")
            assert "echo ok" in script["content"]
    finally:
        disable_agent_management()
        set_skills_change_notifier(None)


async def test_exposed_agent_allows_owner_turn_and_refuses_someone_else(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-turn")
        bob = await add_user(session, name="bob-turn")
        room = Room(
            tenant_id=require_tenant_id(),
            name="shared-room",
            description="",
            transport_room_id="!shared-turn:local",
            owner_id=alice.id,
        )
        session.add(room)
        await session.flush()

        open_bot = await add_agent(session, name="open-turn-bot", owner_id=alice.id)
        open_bot.addressing_policy = None  # anyone can address

        alice_mxid = await _add_member_client(session, alice)
        bob_mxid = await _add_member_client(session, bob)
        alice_msg = await _add_room_message(session, room.id, alice_mxid)
        bob_msg = await _add_room_message(session, room.id, bob_mxid)
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-owner",
            room_id=room.id,
            message_id=alice_msg,
        )
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-other",
            room_id=room.id,
            message_id=bob_msg,
        )
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    # Owner's turn succeeds on all four tools even though others can address the agent.
    with call_context(
        CallContext(
            agent_id=open_bot.id,
            session_key=None,
            session=_caller_session("sess-owner", room.id),
        )
    ):
        saved = await save_skill(name="owner-skill", content="# Owner\n")
        assert saved["created"] is True
        listed = await list_skills()
        assert [s["name"] for s in listed["library"]] == ["owner-skill"]
        att = await attach_skill("owner-skill")
        assert att["attached"] is True
        det = await detach_skill("owner-skill")
        assert det["attached"] is False

    # Someone else's turn is refused on list, save (create & edit), attach, and detach.
    with call_context(
        CallContext(
            agent_id=open_bot.id,
            session_key=None,
            session=_caller_session("sess-other", room.id),
        )
    ):
        for fn in (
            lambda: list_skills(),
            lambda: save_skill(name="other-skill", content="# Nope\n"),
            lambda: save_skill(name="owner-skill", content="# Edited\n"),
            lambda: attach_skill("owner-skill"),
            lambda: detach_skill("owner-skill"),
        ):
            with pytest.raises(PermissionError, match="owner has to ask"):
                await fn()


async def test_unknown_asker_refused_on_agent_others_can_address(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-unk")
        open_bot = await add_agent(session, name="open-unk-bot", owner_id=alice.id)
        open_bot.addressing_policy = None
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(
        CallContext(agent_id=open_bot.id, session_key=None, session=None)
    ):
        for fn in (
            lambda: list_skills(),
            lambda: save_skill(name="unk-skill", content="# Nope\n"),
            lambda: attach_skill("unk-skill"),
            lambda: detach_skill("unk-skill"),
        ):
            with pytest.raises(PermissionError, match="owner has to ask"):
                await fn()


async def test_unknown_asker_refused_on_relay_through_open_owner_agent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-relay")
        private_mgr = await add_agent(session, name="relay-mgr-bot", owner_id=alice.id)
        private_mgr.addressing_policy = owner_and_owner_agents_policy().model_dump()
        private_mgr.can_manage_agents = True
        open_peer = await add_agent(session, name="open-relay-peer", owner_id=alice.id)
        open_peer.addressing_policy = None  # anyone can message this peer
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(
        CallContext(agent_id=private_mgr.id, session_key=None, session=None)
    ):
        for fn in (
            lambda: list_skills(),
            lambda: save_skill(name="relay-skill", content="# Nope\n"),
            lambda: attach_skill("relay-skill"),
            lambda: detach_skill("relay-skill"),
        ):
            with pytest.raises(PermissionError, match="open-relay-peer"):
                await fn()


async def test_attach_and_detach_refused_for_agent_owner_does_not_own(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-xown")
        bob = await add_user(session, name="bob-xown")
        alice_mgr = await add_agent(session, name="alice-xown-mgr", owner_id=alice.id)
        alice_mgr.addressing_policy = owner_only_policy([]).model_dump()
        alice_mgr.can_manage_agents = True
        bob_bot = await add_agent(session, name="bob-xown-bot", owner_id=bob.id)
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]
    enable_agent_management(object())  # type: ignore[arg-type]
    try:
        with call_context(
            CallContext(agent_id=alice_mgr.id, session_key=None, session=None)
        ):
            await save_skill(name="alice-only", content="# Mine\n")
            with pytest.raises(ValueError, match="not found for your owner"):
                await attach_skill("alice-only", agent_name=bob_bot.name)
            with pytest.raises(ValueError, match="not found for your owner"):
                await detach_skill("alice-only", agent_name=bob_bot.name)
    finally:
        disable_agent_management()


async def test_attach_and_detach_other_agent_refused_when_management_permission_off(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-mgmt")
        solo = await add_agent(session, name="solo-mgmt-bot", owner_id=alice.id)
        solo.addressing_policy = owner_only_policy([]).model_dump()
        solo.can_manage_agents = False
        mgr = await add_agent(session, name="mgr-mgmt-bot", owner_id=alice.id)
        mgr.addressing_policy = owner_only_policy([]).model_dump()
        mgr.can_manage_agents = True
        peer = await add_agent(session, name="peer-mgmt-bot", owner_id=alice.id)
        peer.addressing_policy = owner_only_policy([]).model_dump()
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    # (a) Calling agent lacks can_manage_agents: can attach to self, refused for peer.
    with call_context(CallContext(agent_id=solo.id, session_key=None, session=None)):
        await save_skill(name="mgmt-skill", content="# Mgmt\n")
        att_self = await attach_skill("mgmt-skill")
        assert att_self["attached"] is True
        with pytest.raises(PermissionError, match="not allowed to manage agents"):
            await attach_skill("mgmt-skill", agent_name=peer.name)
        with pytest.raises(PermissionError, match="not allowed to manage agents"):
            await detach_skill("mgmt-skill", agent_name=peer.name)

    # (b) Calling agent has can_manage_agents, but workspace agent management is off.
    enable_agent_management(
        object(),  # type: ignore[arg-type]
        workspace_allowed=lambda _tid: False,
        restricted=True,
    )
    try:
        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            with pytest.raises(PermissionError, match=WORKSPACE_NOT_ENABLED_MESSAGE):
                await attach_skill("mgmt-skill", agent_name=peer.name)
            with pytest.raises(PermissionError, match=WORKSPACE_NOT_ENABLED_MESSAGE):
                await detach_skill("mgmt-skill", agent_name=peer.name)
    finally:
        disable_agent_management()

    # (c) Agent management is not switched on for the server at all: self attach
    # still works, targeting another agent is refused.
    with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
        att_self = await attach_skill("mgmt-skill")
        assert att_self["attached"] is True
        with pytest.raises(
            PermissionError, match="not turned on on this Switch server"
        ):
            await attach_skill("mgmt-skill", agent_name=peer.name)
        with pytest.raises(
            PermissionError, match="not turned on on this Switch server"
        ):
            await detach_skill("mgmt-skill", agent_name=peer.name)


async def test_stale_non_owner_turn_plus_owner_queued_turn_fails_closed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """B1: a non-owner's 31-minute-old running turn plus the owner's fresh
    queued turn must return 'unknown' (fail closed), never 'owner', in both
    session scope and controller-room scope."""
    async with session_factory() as session:
        alice = await add_user(session, name="alice-stale")
        bob = await add_user(session, name="bob-stale")
        room = Room(
            tenant_id=require_tenant_id(),
            name="stale-room",
            description="",
            transport_room_id="!stale:local",
            owner_id=alice.id,
        )
        session.add(room)
        await session.flush()

        open_bot = await add_agent(session, name="open-stale-bot", owner_id=alice.id)
        open_bot.addressing_policy = None  # others can address

        alice_mxid = await _add_member_client(session, alice)
        bob_mxid = await _add_member_client(session, bob)
        bob_msg = await _add_room_message(session, room.id, bob_mxid)
        alice_msg = await _add_room_message(session, room.id, alice_mxid)

        stale_ts = datetime.now(UTC) - timedelta(minutes=31)
        # Same session: bob's 31-minute running turn + alice's fresh queued turn.
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-mixed",
            room_id=room.id,
            message_id=bob_msg,
            turn_id="turn-bob-stale",
            status="running",
            updated_at=stale_ts,
        )
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-mixed",
            room_id=room.id,
            message_id=alice_msg,
            turn_id="turn-alice-queued",
            status="queued",
        )
        # Controller room scope: bob's stale turn in sess-ctrl-1, alice's fresh turn in sess-ctrl-2.
        ctrl_room = Room(
            tenant_id=require_tenant_id(),
            name="stale-ctrl-room",
            description="",
            transport_room_id="!stale-ctrl:local",
            owner_id=alice.id,
        )
        session.add(ctrl_room)
        await session.flush()
        bob_ctrl_msg = await _add_room_message(session, ctrl_room.id, bob_mxid)
        alice_ctrl_msg = await _add_room_message(session, ctrl_room.id, alice_mxid)
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-ctrl-1",
            room_id=ctrl_room.id,
            message_id=bob_ctrl_msg,
            turn_id="turn-ctrl-bob",
            status="running",
            updated_at=stale_ts,
        )
        await _add_turn_under_way(
            session,
            agent_id=open_bot.id,
            session_id="sess-ctrl-2",
            room_id=ctrl_room.id,
            message_id=alice_ctrl_msg,
            turn_id="turn-ctrl-alice",
            status="queued",
        )
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    controller_sess = CallerSession(
        id="holder-1",
        host_id="host-1",
        epoch="e1",
        room_id=ctrl_room.id,
        placed_by_controller=True,
    )
    for caller in (_caller_session("sess-mixed", room.id), controller_sess):
        with call_context(
            CallContext(agent_id=open_bot.id, session_key=None, session=caller)
        ):
            for fn in (
                lambda: list_skills(),
                lambda: save_skill(name="stale-skill", content="# Nope\n"),
                lambda: attach_skill("stale-skill"),
                lambda: detach_skill("stale-skill"),
            ):
                with pytest.raises(PermissionError, match="when the current turn ends"):
                    await fn()


async def test_save_skill_waits_for_inflight_peer_attach_and_refuses_without_manage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two-connection regression test: while another connection is attaching a
    skill to a peer agent (holding Agent then Skill FOR UPDATE), a caller
    without `can_manage_agents` calling `save_skill` must block on the Skill
    row lock, see the new peer attachment after commit, and refuse so the peer
    keeps the original skill content."""
    async with session_factory() as session:
        alice = await add_user(session, name="alice-race")
        solo = await add_agent(session, name="solo-race-bot", owner_id=alice.id)
        solo.addressing_policy = owner_only_policy([]).model_dump()
        solo.can_manage_agents = False
        peer = await add_agent(session, name="peer-race-bot", owner_id=alice.id)
        peer.addressing_policy = owner_only_policy([]).model_dump()
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(CallContext(agent_id=solo.id, session_key=None, session=None)):
        created = await save_skill(name="race-skill", content="# Original\n")
        skill_id = created["id"]

    attach_locked = asyncio.Event()

    async def inflight_attach() -> None:
        async with session_factory() as session:
            skill_row = await _SKILL_STORE.get(session, skill_id)
            assert skill_row is not None
            added = await attach_skill_to_agent_checked(session, peer.id, skill_row)
            assert added is True
            attach_locked.set()
            await asyncio.sleep(0.15)
            await session.commit()

    async def concurrent_save() -> None:
        await attach_locked.wait()
        with call_context(
            CallContext(agent_id=solo.id, session_key=None, session=None)
        ):
            with pytest.raises(PermissionError, match="not allowed to manage agents"):
                await save_skill(name="race-skill", content="# Hijacked\n")

    await asyncio.gather(inflight_attach(), concurrent_save())

    async with session_factory() as session:
        bundle = await _SKILL_STORE.get_bundle(session, skill_id)
        assert bundle is not None
        assert "# Original" in bundle.content
        assert "# Hijacked" not in bundle.content


async def test_attach_skill_warns_when_controller_lacks_isolated_skills(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-ctrl")
        tenant_id = require_tenant_id()
        old_ctrl = AgentController(
            tenant_id=tenant_id,
            owner_id=alice.id,
            name="old-laptop",
            kind="console",
            features=[],
        )
        new_ctrl = AgentController(
            tenant_id=tenant_id,
            owner_id=alice.id,
            name="new-laptop",
            kind="console",
            features=["skills.isolated"],
        )
        session.add_all([old_ctrl, new_ctrl])
        await session.flush()

        old_bot = await add_agent(session, name="old-ctrl-bot", owner_id=alice.id)
        old_bot.addressing_policy = owner_only_policy([]).model_dump()
        new_bot = await add_agent(session, name="new-ctrl-bot", owner_id=alice.id)
        new_bot.addressing_policy = owner_only_policy([]).model_dump()
        session.add_all(
            [
                AgentDefinition(
                    tenant_id=tenant_id,
                    agent_id=old_bot.id,
                    owner_id=alice.id,
                    controller_id=old_ctrl.id,
                    revision=1,
                    desired_state="running",
                    definition={"provider": "claude", "instructions": "Hi"},
                ),
                AgentDefinition(
                    tenant_id=tenant_id,
                    agent_id=new_bot.id,
                    owner_id=alice.id,
                    controller_id=new_ctrl.id,
                    revision=1,
                    desired_state="running",
                    definition={"provider": "claude", "instructions": "Hi"},
                ),
            ]
        )
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(CallContext(agent_id=old_bot.id, session_key=None, session=None)):
        await save_skill(name="ctrl-skill", content="# Ctrl\n")
        res_old = await attach_skill("ctrl-skill")
        assert res_old["attached"] is True
        assert (
            "needs a Switch Console update before it can use it" in res_old["warning"]
        )

    with call_context(CallContext(agent_id=new_bot.id, session_key=None, session=None)):
        res_new = await attach_skill("ctrl-skill")
        assert res_new["attached"] is True
        assert "warning" not in res_new


async def test_save_skill_explicit_empty_description_clears_frontmatter(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Passing description='' explicitly must clear the frontmatter description
    in SKILL.md instead of falling back to the frontmatter's old description."""
    _owner, mgr, _peer = await _seed_owner_agents(
        session_factory, owner_name="s-empty-desc"
    )
    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
        saved = await save_skill(
            name="clear-desc",
            description="",
            content="---\nname: clear-desc\ndescription: Old frontmatter desc\n---\n# Body\n",
        )
        assert saved["description"] == ""
        await attach_skill("clear-desc")
        main = await read_skill("clear-desc")
        assert "Old frontmatter desc" not in main["content"]


async def test_shared_registration_token_agents_cannot_access_shared_library(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Agents registered on the shared token (bootstrap owner) have
    `acting_owner_id == None` and cannot read or write a shared Library."""
    from switch_core.bridges.agent.registration_bootstrap import ensure_bootstrap_owner
    from switch_core.db.stores.user_store import UserStore

    async with session_factory() as session:
        bootstrap = await ensure_bootstrap_owner(session, UserStore())

        agent_a = await add_agent(session, name="shared-tok-a", owner_id=bootstrap.id)
        agent_b = await add_agent(session, name="shared-tok-b", owner_id=bootstrap.id)
        agent_b.can_manage_agents = True
        s = Skill(
            tenant_id=require_tenant_id(),
            slug="bootstrap-skill",
            title="Bootstrap Skill",
            description="Should not be reachable",
            owner_id=bootstrap.id,
        )
        await _SKILL_STORE.create_with_files(
            session,
            s,
            content="---\nname: bootstrap-skill\n---\n# Secret\n",
            files={},
        )
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    for agent in (agent_a, agent_b):
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            for fn in (
                lambda: list_skills(),
                lambda: save_skill(name="stolen", content="# Nope\n"),
                lambda: attach_skill("bootstrap-skill"),
                lambda: detach_skill("bootstrap-skill"),
            ):
                with pytest.raises(PermissionError, match="has no owner"):
                    await fn()


async def test_skills_flag_off_refuses_tools_and_read_skill_says_turned_off(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-flag")
        bot = await add_agent(session, name="flag-bot", owner_id=alice.id)
        bot.addressing_policy = owner_only_policy([]).model_dump()
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=bot.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={
                    "provider": "claude",
                    "instructions": "Hi",
                    "skills": [
                        {
                            "name": "builtin-one",
                            "content": "---\nname: builtin-one\n---\n# Built-in\n",
                        }
                    ],
                },
            )
        )
        lib_skill = Skill(
            tenant_id=require_tenant_id(),
            slug="attached-lib",
            title="Attached Lib",
            description="Attached before flag off",
            owner_id=alice.id,
        )
        await _SKILL_STORE.create_with_files(
            session,
            lib_skill,
            content="---\nname: attached-lib\n---\n# Lib\n",
            files={},
        )
        await _SKILL_STORE.attach_to_agent(session, bot.id, lib_skill.id)
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory, skills_on=False))  # type: ignore[arg-type]
    with call_context(CallContext(agent_id=bot.id, session_key=None, session=None)):
        builtin = await read_skill("builtin-one")
        assert "Built-in" in builtin["content"]
        with pytest.raises(ValueError, match="Skills are turned off"):
            await read_skill("attached-lib")
        with pytest.raises(ValueError, match="not attached"):
            await read_skill("never-attached")
        for fn in (
            lambda: list_skills(),
            lambda: save_skill(name="s1", content="# hi\n"),
            lambda: attach_skill("s1"),
            lambda: detach_skill("s1"),
        ):
            with pytest.raises(ValueError, match="not enabled"):
                await fn()


async def test_central_limits_and_singular_copy_enforced(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-lim")
        bot = await add_agent(session, name="lim-bot", owner_id=alice.id)
        bot.addressing_policy = owner_only_policy([]).model_dump()
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=bot.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={
                    "provider": "claude",
                    "instructions": "Hi",
                    "skills": [
                        {
                            "name": "builtin-one",
                            "content": "---\nname: builtin-one\n---\n# Built-in\n",
                        }
                    ],
                },
            )
        )
        await session.commit()

    init_operations_protocol(_FakeProtocol(session_factory, skills_on=True))  # type: ignore[arg-type]
    set_skill_limits(
        SkillLimits(max_file_bytes=32, max_extra_files=1, max_skills_per_agent=1)
    )
    try:
        with call_context(CallContext(agent_id=bot.id, session_key=None, session=None)):
            with pytest.raises(ValueError, match="at most 32 bytes"):
                await save_skill(
                    name="lim-skill",
                    content="# Hi\n",
                    files={"notes.md": "x" * 100},
                )
            with pytest.raises(ValueError, match="at most 1 extra file$"):
                await save_skill(
                    name="lim-skill",
                    content="# Hi\n",
                    files={"a.md": "a", "b.md": "b"},
                )
            await save_skill(name="lim-skill", content="# Hi\n")
            with pytest.raises(ValueError, match="at most 1 skill total"):
                await attach_skill("lim-skill")
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)


async def test_tools_follow_skill_sharing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A skill someone else shares is listed only while sharing is on, and a
    copy kept after they stopped sharing it can't be saved over or attached."""
    _owner, mgr, peer = await _seed_owner_agents(session_factory, owner_name="s-shr")
    async with session_factory() as session:
        bob = await add_user(session, name="s-shr-bob")
        shared = await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="standup",
                title="Standup",
                description="Write the standup.",
                owner_id=bob.id,
                read_visibility="public",
            ),
            content="---\nname: standup\ndescription: Write the standup.\n---\n",
        )
        await _SKILL_STORE.attach_to_agent(session, mgr.id, shared.skill.id)
        await session.commit()
    init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

    async def set_sharing(on: bool) -> None:
        async with session_factory() as session:
            await _SKILL_STORE.set_sharing_on(session, on)
            await session.commit()

    with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
        assert [s["name"] for s in (await list_skills())["attached"]] == ["standup"]
        await set_sharing(False)
        assert (await list_skills())["attached"] == []
        await set_sharing(True)

        async with session_factory() as session:
            skill = await _SKILL_STORE.get(session, shared.skill.id, for_update=True)
            assert skill is not None
            await _SKILL_STORE.keep_copies_for_others(session, skill, "unshared")
            skill.read_visibility = "private"
            await session.commit()
        listed = await list_skills()
        [kept] = listed["attached"]
        # Ada's Library doesn't offer the copy she keeps.
        assert listed["library"] == []
        with pytest.raises(ValueError, match="can't be changed"):
            await save_skill(name=kept["name"], content="# Mine now\n")
        # On the agent that has it already, attaching it again changes nothing.
        again = await attach_skill(name=kept["name"])
        assert (again["agent_id"], again["already_attached"]) == (mgr.id, True)
        enable_agent_management(object())  # type: ignore[arg-type]
        try:
            with pytest.raises(ValueError, match="Duplicate it"):
                await attach_skill(name=kept["name"], agent_name=peer.name)
        finally:
            disable_agent_management()


async def test_list_skills_surfaces_storage_unavailable(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`list_skills` maps S3 storage unavailability to the clean RuntimeError."""
    owner, mgr, _peer = await _seed_owner_agents(session_factory, owner_name="s-s3u")
    mem = InMemoryObjectClient()
    set_skill_blob_store(
        DefaultSkillBlobStore(write_mode="s3", object_client=mem, cache_max_bytes=0)
    )
    try:
        async with session_factory() as session:
            saved = await _SKILL_STORE.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="s3-unavail",
                    title="S3 Unavail",
                    description="Stored in S3.",
                    owner_id=owner.id,
                ),
                content="---\nname: s3-unavail\ndescription: Stored in S3.\n---\n# Hi\n",
            )
            await _SKILL_STORE.attach_to_agent(session, mgr.id, saved.skill.id)
            await session.commit()

        async def _down(key: str, **_kwargs: Any) -> bytes:
            raise ObjectStorageUnavailableError(f"s3 down for {key}")

        monkeypatch.setattr(mem, "get", _down)
        init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]
        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            with pytest.raises(
                RuntimeError, match="temporarily unavailable"
            ) as exc_info:
                await list_skills()
            assert type(exc_info.value) is RuntimeError
    finally:
        reset_skill_blob_store()


async def test_save_skill_missing_object_reports_unavailable_and_writes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """`save_skill` on an existing skill whose S3 object is missing raises the
    clean 'files are unavailable' error and leaves DB, S3, and audit untouched."""
    _owner, mgr, _peer = await _seed_owner_agents(session_factory, owner_name="s-s3m")
    mem = InMemoryObjectClient()
    set_skill_blob_store(
        DefaultSkillBlobStore(write_mode="s3", object_client=mem, cache_max_bytes=0)
    )
    try:
        init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]
        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            created = await save_skill(
                name="broken-s3",
                title="Original Title",
                description="Original desc",
                content="# Original\n",
            )

        async with session_factory() as session:
            before = await _SKILL_STORE.get(session, created["id"])
            assert before is not None
            before_updated_at = before.updated_at
            audit_before = (
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.action == AuditAction.SKILL_SAVED_BY_AGENT,
                            AuditEvent.target_id == created["id"],
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audit_before) == 1

        # Remove the S3 object out from under the skill row.
        assert len(mem.objects) == 1
        mem.objects.clear()

        with call_context(CallContext(agent_id=mgr.id, session_key=None, session=None)):
            with pytest.raises(RuntimeError, match="files are unavailable") as exc_info:
                await save_skill(
                    name="broken-s3",
                    title="Updated Title",
                    description="Updated desc",
                    content="# Updated\n",
                )
            assert type(exc_info.value) is RuntimeError

        assert mem.objects == {}
        async with session_factory() as session:
            after = await _SKILL_STORE.get(session, created["id"])
            assert after is not None
            assert after.title == "Original Title"
            assert after.description == "Original desc"
            assert after.updated_at == before_updated_at
            audit_after = (
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.action == AuditAction.SKILL_SAVED_BY_AGENT,
                            AuditEvent.target_id == created["id"],
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audit_after) == 1
    finally:
        reset_skill_blob_store()
