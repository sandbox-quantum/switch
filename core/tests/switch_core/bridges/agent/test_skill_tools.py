"""Tests for PR 2a: agent MCP skill tools (`list_skills`, `save_skill`, `attach_skill`, `detach_skill`)
and connector-style owner approval on attach."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import (
    AddressingPolicy,
    AddressingRule,
    owner_and_owner_agents_policy,
    owner_only_policy,
)
from switch_core.bridges.agent import agent_change_requests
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
from switch_core.clients.actor import SystemActor
from switch_core.clients.agent_admin import AgentRequests
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    AgentDefinition,
    AuditEvent,
    Room,
    Skill,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    SkillLimits,
    set_skill_limits,
)
from switch_core.skills_service import set_skills_change_notifier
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


class _FakeAdmin(SystemActor):
    def __init__(self, notices: list[dict[str, Any]]) -> None:
        self._notices = notices

    async def send_admin(
        self,
        room_id: str,
        text: str,
        *,
        message_type: Any = None,
        thread_root_id: str | None = None,
        extra_content: dict[str, Any] | None = None,
    ) -> str:
        eid = f"ev-{len(self._notices) + 1}"
        self._notices.append(
            {
                "event_id": eid,
                "room_id": room_id,
                "body": text,
                "extra": extra_content,
            }
        )
        return eid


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
        self.agent_requests = AgentRequests(session_factory)
        self.posted_notices: list[dict[str, Any]] = []
        fake_admin = _FakeAdmin(self.posted_notices)
        self.client_lifecycle = SimpleNamespace(
            get_by_type=lambda kind, _tid: [fake_admin] if kind == "admin" else []
        )


async def test_private_agent_save_attach_detach_runnable_scripts_and_audit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-tools")
            private_agent = await add_agent(
                session,
                name="private-bot",
                owner_id=alice.id,
                display_name="Private Bot",
            )
            private_agent.addressing_policy = (
                owner_and_owner_agents_policy().model_dump()
            )
            private_agent.can_manage_agents = True
            peer_agent = await add_agent(session, name="peer-bot", owner_id=alice.id)
            peer_agent.addressing_policy = owner_only_policy([]).model_dump()
            for a in (private_agent, peer_agent):
                session.add(
                    AgentDefinition(
                        tenant_id=require_tenant_id(),
                        agent_id=a.id,
                        owner_id=alice.id,
                        controller_id=None,
                        revision=1,
                        desired_state="running",
                        definition={"provider": "claude", "instructions": "Helpful."},
                    )
                )
            await session.commit()

        init_operations_protocol(_FakeProtocol(session_factory))  # type: ignore[arg-type]

        caller_sess = CallerSession(
            id="sess-1",
            host_id="host-1",
            epoch="e1",
            room_id="room-abc",
            placed_by_controller=False,
        )
        with call_context(
            CallContext(
                agent_id=private_agent.id, session_key="sk-1", session=caller_sess
            )
        ):
            # 1. Save a multi-file skill including a runnable script (.sh)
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

            # 2. list_skills shows owner's Library for private agent
            listed = await list_skills()
            assert listed["library_visible"] is True
            assert [s["name"] for s in listed["library"]] == ["release-guide"]
            assert listed["attached"] == []

            # 3. Owner-only agents attach freely (no approval required)
            att_self = await attach_skill("release-guide")
            assert att_self["attached"] is True
            assert att_self["agent_id"] == private_agent.id

            att_peer = await attach_skill("release-guide", agent_name="peer-bot")
            assert att_peer["attached"] is True
            assert att_peer["agent_id"] == peer_agent.id

            # 4. Shared skill edit applies immediately and notifies attached agents
            notifier.changed.clear()
            notifier.nudged.clear()
            updated = await save_skill(
                name="release-guide",
                content="# Release Guide v2\nRun tests and lint.\n",
            )
            assert updated["created"] is False
            assert set(notifier.changed[-1]) == {private_agent.id, peer_agent.id}
            assert notifier.nudged

            # read_skill reads the updated SKILL.md and runnable script
            main = await read_skill("release-guide")
            assert "Run tests and lint." in main["content"]
            script = await read_skill("release-guide", "scripts/check.sh")
            assert "echo ok" in script["content"]

            # 5. Detach from peer agent
            det = await detach_skill("release-guide", agent_name="peer-bot")
            assert det["attached"] is False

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
            assert AuditAction.SKILL_SAVED_BY_AGENT in actions
            assert AuditAction.SKILL_ATTACHED_BY_AGENT in actions
            assert AuditAction.SKILL_DETACHED_BY_AGENT in actions
    finally:
        set_skills_change_notifier(None)


async def test_exposed_agent_saves_freely_and_holds_attach_for_owner_approval(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-exposed")
            room = Room(
                tenant_id=require_tenant_id(),
                name="shared-room",
                description="Shared test room",
                transport_room_id="!shared:local",
                owner_id=alice.id,
            )
            session.add(room)
            await session.flush()

            open_agent = await add_agent(session, name="open-bot", owner_id=alice.id)
            open_agent.addressing_policy = None
            custom_agent = await add_agent(
                session, name="custom-bot", owner_id=alice.id
            )
            custom_agent.addressing_policy = AddressingPolicy(
                allow=[AddressingRule(rooms=[room.id], users="*", agents=[])]
            ).model_dump()
            private_mgr = await add_agent(session, name="mgr-bot", owner_id=alice.id)
            private_mgr.addressing_policy = owner_only_policy([]).model_dump()
            private_mgr.can_manage_agents = True
            private_no_mgr = await add_agent(
                session, name="solo-bot", owner_id=alice.id
            )
            private_no_mgr.addressing_policy = owner_only_policy([]).model_dump()
            private_no_mgr.can_manage_agents = False
            await session.commit()

        protocol = _FakeProtocol(session_factory)
        init_operations_protocol(protocol)  # type: ignore[arg-type]
        room_sess = CallerSession(
            id="sess-room",
            host_id="host-1",
            epoch="e1",
            room_id=room.id,
            placed_by_controller=False,
        )

        # Exposed agent: list_skills hides private Library, save_skill succeeds freely,
        # attach_skill holds for owner approval instead of refusing!
        with call_context(
            CallContext(
                agent_id=open_agent.id, session_key="sk-open", session=room_sess
            )
        ):
            listed = await list_skills()
            assert listed["library_visible"] is False
            assert listed["library"] == []

            saved = await save_skill(
                name="room-helper",
                title="Room Helper",
                description="Helps in shared rooms",
                content="# Room Helper\nBe concise.\n",
            )
            assert saved["created"] is True

            held = await attach_skill("room-helper")
            assert held["status"] == "awaiting_confirmation"
            assert held["agent_name"] == "open-bot"
            assert held["skill_name"] == "room-helper"
            assert protocol.posted_notices

        # Before owner approves, skill is NOT attached.
        async with session_factory() as session:
            before = await _SKILL_STORE.list_agent_skills(session, open_agent.id)
            assert before == []

        # Cross-pod replay path: confirm the persisted action directly via _replay_action.
        pending = await protocol.agent_requests.take_change_async(room.id, "open-bot")
        assert pending is not None
        assert pending.action is not None
        assert pending.action["kind"] == "skill_attach"
        assert (
            agent_change_requests.made_result(pending, alice.name)
            == f"✅ **Approved by {alice.name}** · open-bot has the new skill"
        )
        from dataclasses import replace

        await agent_change_requests.apply_change_request(
            protocol,  # type: ignore[arg-type]
            replace(pending, apply=None),
        )

        async with session_factory() as session:
            after = await _SKILL_STORE.list_agent_skills(session, open_agent.id)
            assert [s.slug for s in after] == ["room-helper"]
            audits = list(
                (
                    await session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.action == AuditAction.SKILL_ATTACHED_BY_AGENT,
                            AuditEvent.target_id == saved["id"],
                        )
                    )
                ).all()
            )
            assert audits and audits[-1].details["approved_by_owner"] is True

        # Re-attaching an already-attached skill returns immediately without holding.
        with call_context(
            CallContext(
                agent_id=open_agent.id, session_key="sk-open", session=room_sess
            )
        ):
            again = await attach_skill("room-helper")
            assert again["attached"] is True
            assert again["already_attached"] is True

            # Detach is allowed freely even for exposed agents.
            det = await detach_skill("room-helper")
            assert det["attached"] is False

        # Private manager attaching to an exposed target agent ALSO holds for approval.
        with call_context(
            CallContext(
                agent_id=private_mgr.id, session_key="sk-mgr", session=room_sess
            )
        ):
            held_target = await attach_skill("room-helper", agent_name="custom-bot")
            assert held_target["status"] == "awaiting_confirmation"
            assert held_target["agent_name"] == "custom-bot"

        # Private agent WITHOUT can_manage_agents cannot attach to another agent.
        with call_context(
            CallContext(agent_id=private_no_mgr.id, session_key=None, session=None)
        ):
            with pytest.raises(ValueError, match="Can manage agents"):
                await attach_skill("room-helper", agent_name="open-bot")
    finally:
        set_skills_change_notifier(None)


async def test_shared_registration_token_agents_cannot_access_shared_library(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Comparison item 1: agents registered on the shared token (bootstrap owner)
    have `acting_owner_id == None` and cannot read or write a shared Library."""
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
            listed = await list_skills()
            assert listed["library_visible"] is False
            assert listed["library"] == []
            with pytest.raises(ValueError, match="has no owner"):
                await save_skill(name="stolen", content="# Nope\n")
            with pytest.raises(ValueError, match="has no owner"):
                await attach_skill("bootstrap-skill")
            with pytest.raises(ValueError, match="has no owner"):
                await detach_skill("bootstrap-skill")


async def test_skills_flag_off_and_central_limits_enforced(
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
        await session.commit()

    # Flag off: Library tools refuse cleanly, built-in read_skill still works.
    init_operations_protocol(_FakeProtocol(session_factory, skills_on=False))  # type: ignore[arg-type]
    with call_context(CallContext(agent_id=bot.id, session_key=None, session=None)):
        builtin = await read_skill("builtin-one")
        assert "Built-in" in builtin["content"]
        for fn in (
            lambda: list_skills(),
            lambda: save_skill(name="s1", content="# hi\n"),
            lambda: attach_skill("s1"),
            lambda: detach_skill("s1"),
        ):
            with pytest.raises(ValueError, match="not enabled"):
                await fn()

    # Flag on + lowered central limits: save_skill and attach_skill enforce them.
    init_operations_protocol(_FakeProtocol(session_factory, skills_on=True))  # type: ignore[arg-type]
    set_skill_limits(SkillLimits(max_file_bytes=32, max_skills_per_agent=1))
    try:
        with call_context(CallContext(agent_id=bot.id, session_key=None, session=None)):
            with pytest.raises(ValueError, match="at most 32 bytes"):
                await save_skill(
                    name="lim-skill",
                    content="# Hi\n",
                    files={"notes.md": "x" * 100},
                )
            await save_skill(name="lim-skill", content="# Hi\n")
            # Agent already has 1 built-in skill, so max_skills_per_agent=1 blocks attach!
            with pytest.raises(ValueError, match="at most 1 skills"):
                await attach_skill("lim-skill")
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)
