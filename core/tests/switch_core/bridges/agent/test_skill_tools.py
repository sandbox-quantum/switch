"""Tests for PR 2 Checkpoint A: agent MCP skill tools (`list_skills`, `save_skill`, `attach_skill`, `detach_skill`)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import (
    AddressingPolicy,
    AddressingRule,
    owner_and_owner_agents_policy,
    owner_only_policy,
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
from switch_core.db.models import AgentDefinition, AuditEvent, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.skills import SkillUpdateRequest, get_skill, update_skill
from switch_core.trust.client import NullTrustClient, TrustCheckResult, TrustFinding
from switch_core.trust.skills import set_skills_trust_client
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()
_USER_STORE = UserStore()


class _BlockingTrustClient:
    def __init__(self) -> None:
        self.seen_room_ids: list[str] = []

    async def is_active(self, tenant_id: str) -> bool:
        return True

    async def check(
        self, *, tenant_id: str, role: str, room_id: str, content: str
    ) -> TrustCheckResult:
        self.seen_room_ids.append(room_id)
        if "SECRET_LEAK" in content:
            return TrustCheckResult(
                outcome="blocked",
                policy_id="p1",
                policy_name="Default",
                findings=(
                    TrustFinding(
                        category="secrets",
                        detector_name="api_key",
                        severity="high",
                    ),
                ),
            )
        return TrustCheckResult(outcome="ok", policy_id="p1", policy_name="Default")


async def test_private_agent_save_attach_detach_audit_provenance_and_human_clear(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-tools")
        private_agent = await add_agent(
            session, name="private-bot", owner_id=alice.id, display_name="Private Bot"
        )
        private_agent.addressing_policy = owner_and_owner_agents_policy().model_dump()
        private_agent.can_manage_agents = True
        peer_agent = await add_agent(session, name="peer-bot", owner_id=alice.id)
        peer_agent.addressing_policy = owner_only_policy([]).model_dump()
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=private_agent.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Helpful."},
            )
        )
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=peer_agent.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Peer."},
            )
        )
        await session.commit()

    init_operations_protocol(
        SimpleNamespace(session_factory=session_factory)  # type: ignore[arg-type]
    )

    caller_sess = CallerSession(
        id="sess-1",
        host_id="host-1",
        epoch="e1",
        room_id="room-abc",
        placed_by_controller=False,
    )
    with call_context(
        CallContext(agent_id=private_agent.id, session_key="sk-1", session=caller_sess)
    ):
        # 1. Save a multi-file skill to owner's Library
        saved = await save_skill(
            name="release-guide",
            title="Release Guide",
            description="How to cut a release.",
            content="# Release Guide\nRun tests first.\n",
            files={"references/steps.md": "1. Tag\n2. Push\n"},
        )
        assert saved["created"] is True
        assert saved["name"] == "release-guide"
        assert saved["file_count"] == 2

        # 2. list_skills shows owner's Library for private agent
        listed = await list_skills()
        assert listed["library_visible"] is True
        assert [s["name"] for s in listed["library"]] == ["release-guide"]
        assert listed["attached"] == []

        # 3. Attach to self and to peer agent (allowed via can_manage_agents)
        att_self = await attach_skill("release-guide")
        assert att_self["attached"] is True
        assert att_self["agent_id"] == private_agent.id

        att_peer = await attach_skill("release-guide", agent_name="peer-bot")
        assert att_peer["attached"] is True
        assert att_peer["agent_id"] == peer_agent.id

        # Now read_skill works on the attached skill and companion file
        main = await read_skill("release-guide")
        assert "Run tests first." in main["content"]
        extra = await read_skill("release-guide", "references/steps.md")
        assert "1. Tag" in extra["content"]

        # 4. Detach from peer agent
        det = await detach_skill("release-guide", agent_name="peer-bot")
        assert det["attached"] is False

        # 5. Trust blocks secret in save_skill and uses connected room_id
        trust_client = _BlockingTrustClient()
        set_skills_trust_client(trust_client)  # type: ignore[arg-type]
        try:
            with pytest.raises(ValueError, match="Switch Trust stopped this skill"):
                await save_skill(
                    name="bad-secret",
                    content="# Secret\nSECRET_LEAK\n",
                )
            assert "room-abc" in trust_client.seen_room_ids
        finally:
            set_skills_trust_client(NullTrustClient())

    # Verify saved_by_agent provenance in gateway API + audit rows
    async with session_factory() as session:
        detail = await get_skill(saved["id"], alice, session, _SKILL_STORE, _USER_STORE)
        assert detail.saved_by_agent_id == private_agent.id
        assert detail.saved_by_agent_name == "Private Bot"

        # Subsequent human edit clears saved_by_agent_id
        edited = await update_skill(
            saved["id"],
            SkillUpdateRequest(title="Release Guide (Human)"),
            alice,
            session,
            _SKILL_STORE,
            session_factory,
        )
        assert edited.saved_by_agent_id is None
        assert edited.saved_by_agent_name is None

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


async def test_others_can_address_gates_list_skills_and_refuses_direct_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-exposed")
        # Open policy ("anyone") AND custom policy allowing another person
        open_agent = await add_agent(session, name="open-bot", owner_id=alice.id)
        open_agent.addressing_policy = None
        custom_agent = await add_agent(session, name="custom-bot", owner_id=alice.id)
        custom_agent.addressing_policy = AddressingPolicy(
            allow=[AddressingRule(rooms=["r1"], users="*", agents=[])]
        ).model_dump()
        private_no_mgr = await add_agent(session, name="solo-bot", owner_id=alice.id)
        private_no_mgr.addressing_policy = owner_only_policy([]).model_dump()
        private_no_mgr.can_manage_agents = False

        # Owner has a private Library skill
        from switch_core.db.models import Skill

        s = Skill(
            tenant_id=require_tenant_id(),
            slug="owners-secret-skill",
            title="Secret",
            description="Private",
            owner_id=alice.id,
        )
        await _SKILL_STORE.create_with_files(
            session,
            s,
            content="---\nname: owners-secret-skill\n---\n# Private\n",
            files={},
        )
        await session.commit()

    init_operations_protocol(
        SimpleNamespace(session_factory=session_factory)  # type: ignore[arg-type]
    )

    for exposed in (open_agent, custom_agent):
        with call_context(
            CallContext(agent_id=exposed.id, session_key=None, session=None)
        ):
            listed = await list_skills()
            assert listed["library_visible"] is False
            assert listed["library"] == []

            with pytest.raises(
                ValueError, match="addressed by people other than its owner"
            ):
                await save_skill(name="injected", content="# Nope\n")
            with pytest.raises(
                ValueError, match="addressed by people other than its owner"
            ):
                await attach_skill("owners-secret-skill")
            with pytest.raises(
                ValueError, match="addressed by people other than its owner"
            ):
                await detach_skill("owners-secret-skill")

    # Private agent WITHOUT can_manage_agents cannot attach to another agent
    with call_context(
        CallContext(agent_id=private_no_mgr.id, session_key=None, session=None)
    ):
        with pytest.raises(ValueError, match="Can manage agents"):
            await attach_skill("owners-secret-skill", agent_name="open-bot")
