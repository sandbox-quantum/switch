"""Tests for agent MCP skill tools: list_skills, save_skill, attach_skill, detach_skill."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import (
    AddressingPolicy,
    AddressingRule,
    owner_and_owner_agents_policy,
    owner_only_policy,
)
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.skills import (
    attach_skill,
    detach_skill,
    list_skills,
    read_skill,
    save_skill,
)
from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_OWNER_EMAIL,
    BOOTSTRAP_OWNER_MARKER_META_KEY,
)
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    Agent,
    ApiKey,
    AuditEvent,
    Client,
    Skill,
    User,
    require_tenant_id,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
    get_trust_client,
    get_user_store,
)
from switch_core.gateway.skills import router as skills_router
from switch_core.trust.client import (
    NullTrustClient,
    Role,
    TrustCheckResult,
    TrustClient,
    TrustFinding,
    TrustOutcome,
)
from tests.switch_core.gateway.agent_route_harness import add_user


class _FakeTrustClient(TrustClient):
    def __init__(
        self,
        *,
        active: bool = True,
        outcome: TrustOutcome = "ok",
        findings: tuple[TrustFinding, ...] = (),
    ) -> None:
        self._active = active
        self._outcome = outcome
        self._findings = findings
        self.calls: list[str] = []

    async def is_active(self, tenant_id: str) -> bool:
        return self._active

    async def check(
        self,
        *,
        tenant_id: str,
        role: Role,
        content: str,
        room_id: str,
    ) -> TrustCheckResult:
        self.calls.append(content)
        return TrustCheckResult(
            outcome=self._outcome,
            policy_id="pol-1" if self._outcome != "ok" else None,
            policy_name="Test Policy" if self._outcome != "ok" else None,
            findings=self._findings,
        )


async def _make_agent(
    session: AsyncSession,
    *,
    name: str,
    owner: User,
    display_name: str | None = None,
    addressing_policy: dict[str, Any] | None = None,
    can_manage_agents: bool = False,
) -> Agent:
    suffix = uuid.uuid4().hex[:8]
    api_key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{name}-{suffix}",
        encrypted_key="enc",
        label=name,
        type="agent",
    )
    client = Client(
        transport_user_id=f"@{name}-{suffix}:test.local",
        display_name=display_name or name,
        type="agent",
    )
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name=name,
        display_name=display_name,
        description=f"{name} desc",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile="mcp",
        owner_id=owner.id,
        client_id=client.id,
        api_key_id=api_key.id,
        addressing_policy=addressing_policy,
        can_manage_agents=can_manage_agents,
    )
    session.add(agent)
    await session.flush()
    return agent


def _init_protocol(
    session_factory: async_sessionmaker[AsyncSession],
    trust_client: TrustClient | None = None,
) -> Any:
    prev = op_context._protocol
    fake_protocol = SimpleNamespace(
        session_factory=session_factory,
        trust_client=trust_client or NullTrustClient(),
        telemetry=None,
    )
    op_context.init_operations_protocol(fake_protocol)  # type: ignore[arg-type]
    return prev


def _build_gateway_app(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
) -> FastAPI:
    app = FastAPI()
    app.include_router(skills_router, prefix="/gateway")
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()

    async def _get_user() -> User:
        return user

    async def _get_sess():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_current_user] = _get_user
    app.dependency_overrides[get_session] = _get_sess
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_trust_client] = lambda: NullTrustClient()
    app.dependency_overrides[get_user_store] = lambda: UserStore()
    return app


class TestAgentSkillTools:
    async def test_private_agent_save_list_attach_detach_audit_and_provenance(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-skill-tools")
            private_agent = await _make_agent(
                session,
                name="helper-agent",
                display_name="Helper Bot",
                owner=alice,
                addressing_policy=owner_and_owner_agents_policy().model_dump(),
            )
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            with call_context(
                CallContext(agent_id=private_agent.id, session_key=None, session=None)
            ):
                # Save and attach a new multi-file skill
                saved = await save_skill(
                    name="release-notes",
                    title="Release Notes",
                    description="Draft release notes from commits.",
                    content="# Release Notes\nSummarize changes.\n",
                    files={"references/style.md": "Use active voice.\n"},
                    attach=True,
                )
                assert saved["created"] is True
                assert saved["attached"] is True
                assert saved["name"] == "release-notes"
                assert saved["file_count"] == 2
                assert saved["files"] == ["references/style.md"]
                assert saved["saved_by_agent_id"] == private_agent.id

                # list_skills shows both attached and library
                listed = await list_skills()
                assert listed["library_accessible"] is True
                assert [s["name"] for s in listed["attached"]] == ["release-notes"]
                assert [s["name"] for s in listed["library"]] == ["release-notes"]
                assert listed["library"][0]["attached"] is True
                assert listed["library"][0]["saved_by_agent_id"] == private_agent.id

                # read_skill reads SKILL.md and companion file
                main_doc = await read_skill("release-notes")
                assert "# Release Notes" in main_doc["content"]
                assert main_doc["files"] == ["references/style.md"]
                ref_doc = await read_skill("release-notes", path="references/style.md")
                assert ref_doc["content"] == "Use active voice.\n"

                # Update in place without passing files -> preserves existing companion files
                updated = await save_skill(
                    name="release-notes",
                    content="# Release Notes v2\nUpdated instructions.\n",
                )
                assert updated["created"] is False
                assert updated["files"] == ["references/style.md"]
                assert updated["saved_by_agent_id"] == private_agent.id

                # Detach keeps skill in library, removes from attached
                detached = await detach_skill("release-notes")
                assert detached["detached"] is True
                assert detached["was_attached"] is True
                listed_after_detach = await list_skills()
                assert listed_after_detach["attached"] == []
                assert [s["name"] for s in listed_after_detach["library"]] == [
                    "release-notes"
                ]
                assert listed_after_detach["library"][0]["attached"] is False

                # Re-attach succeeds
                reattached = await attach_skill("release-notes")
                assert reattached["attached"] is True
                assert reattached["already_attached"] is False
        finally:
            op_context._protocol = prev

        # Verify audit rows were recorded for save, attach, detach
        async with session_factory() as session:
            events = (
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.tenant_id == require_tenant_id(),
                            AuditEvent.target_type == "skill",
                            AuditEvent.target_id == saved["id"],
                        )
                    )
                )
                .scalars()
                .all()
            )
            actions = [e.action for e in events]
            assert actions.count(AuditAction.SKILL_SAVED_BY_AGENT.value) == 2
            assert actions.count(AuditAction.SKILL_ATTACHED_BY_AGENT.value) == 2
            assert actions.count(AuditAction.SKILL_DETACHED_BY_AGENT.value) == 1
            for e in events:
                assert e.actor_user_id is None
                assert e.details["agent_id"] == private_agent.id
                assert e.details["agent_name"] == "helper-agent"

        # Verify gateway API exposes saved_by_agent_id / saved_by_agent_name,
        # no-op PATCH preserves them, and a real human PATCH clears them
        app = _build_gateway_app(session_factory, alice)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_list = await http.get("/gateway/skills")
            assert r_list.status_code == 200
            assert r_list.json()[0]["saved_by_agent_id"] == private_agent.id
            assert r_list.json()[0]["saved_by_agent_name"] == "Helper Bot"

            r_detail = await http.get(f"/gateway/skills/{saved['id']}")
            assert r_detail.status_code == 200
            assert r_detail.json()["saved_by_agent_id"] == private_agent.id
            assert r_detail.json()["saved_by_agent_name"] == "Helper Bot"

            r_noop = await http.patch(f"/gateway/skills/{saved['id']}", json={})
            assert r_noop.status_code == 200
            assert r_noop.json()["saved_by_agent_id"] == private_agent.id
            assert r_noop.json()["saved_by_agent_name"] == "Helper Bot"

            r_patch = await http.patch(
                f"/gateway/skills/{saved['id']}",
                json={"title": "Release Notes (Human Edited)"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["saved_by_agent_id"] is None
            assert r_patch.json()["saved_by_agent_name"] is None

    async def test_exposed_agents_refused_and_list_skills_attached_only(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-exposed")
            bob = await add_user(session, name="bob-other")

            # 1. Open ("anyone") agent (no rules / None)
            open_agent = await _make_agent(
                session,
                name="open-agent",
                owner=alice,
                addressing_policy=None,
            )
            # 2. Custom policy admitting Bob (someone other than owner) -> exposed!
            custom_exposed = await _make_agent(
                session,
                name="custom-exposed",
                owner=alice,
                addressing_policy=AddressingPolicy(
                    rules=[AddressingRule(users=[bob.id], agents=[])]
                ).model_dump(),
            )
            # 3. Custom policy admitting only owner (via symbolic owner=True + empty users/agents) -> private!
            custom_private = await _make_agent(
                session,
                name="custom-private",
                owner=alice,
                addressing_policy=AddressingPolicy(
                    rules=[AddressingRule(users=[], agents=[], owner=True)]
                ).model_dump(),
            )
            # 4. Custom policy naming one of Alice's own agents -> fails closed (refused)!
            custom_named_agent = await _make_agent(
                session,
                name="custom-named-agent",
                owner=alice,
                addressing_policy=AddressingPolicy(
                    rules=[AddressingRule(users=[], agents=[custom_private.id])]
                ).model_dump(),
            )

            store = SkillStore()
            attached_skill = await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="attached-one",
                    title="Attached One",
                    description="Attached to open-agent",
                    owner_id=alice.id,
                ),
                content="# Attached\n",
            )
            unattached_skill = await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="secret-lib",
                    title="Secret Lib",
                    description="Owner library only",
                    owner_id=alice.id,
                ),
                content="# Secret\n",
            )
            await store.attach_to_agent(session, open_agent.id, attached_skill.skill.id)
            await store.attach_to_agent(
                session, custom_exposed.id, attached_skill.skill.id
            )
            await store.attach_to_agent(
                session, custom_named_agent.id, attached_skill.skill.id
            )
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            for exposed_agent in (open_agent, custom_exposed, custom_named_agent):
                with call_context(
                    CallContext(
                        agent_id=exposed_agent.id, session_key=None, session=None
                    )
                ):
                    listed = await list_skills()
                    assert listed["library_accessible"] is False
                    assert listed["library"] == []
                    assert [s["name"] for s in listed["attached"]] == ["attached-one"]

                    with pytest.raises(ValueError, match="address you"):
                        await save_skill(name="new-one", content="# Nope\n")
                    with pytest.raises(ValueError, match="address you"):
                        await attach_skill(unattached_skill.skill.slug)
                    with pytest.raises(ValueError, match="address you"):
                        await detach_skill(attached_skill.skill.slug)

            # Custom policy admitting only owner's identity is allowed!
            with call_context(
                CallContext(agent_id=custom_private.id, session_key=None, session=None)
            ):
                listed = await list_skills()
                assert listed["library_accessible"] is True
                assert sorted(s["name"] for s in listed["library"]) == [
                    "attached-one",
                    "secret-lib",
                ]
                res = await save_skill(name="custom-ok", content="# Allowed\n")
                assert res["created"] is True
        finally:
            op_context._protocol = prev

    async def test_other_agent_attach_detach_requires_can_manage_agents_and_same_owner(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-mgr")
            bob = await add_user(session, name="bob-mgr")
            owner_only = owner_only_policy([]).model_dump()
            non_mgr = await _make_agent(
                session,
                name="non-mgr",
                owner=alice,
                addressing_policy=owner_only,
                can_manage_agents=False,
            )
            mgr = await _make_agent(
                session,
                name="mgr-agent",
                owner=alice,
                addressing_policy=owner_only,
                can_manage_agents=True,
            )
            peer = await _make_agent(
                session,
                name="peer-agent",
                owner=alice,
                addressing_policy=owner_only,
            )
            bobs_agent = await _make_agent(
                session,
                name="bobs-agent",
                owner=bob,
                addressing_policy=owner_only,
            )
            store = SkillStore()
            await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="shared-ops",
                    title="Shared Ops",
                    description="Ops checklist",
                    owner_id=alice.id,
                ),
                content="# Ops\n",
            )
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            with call_context(
                CallContext(agent_id=non_mgr.id, session_key=None, session=None)
            ):
                with pytest.raises(ValueError, match="can manage agents"):
                    await attach_skill("shared-ops", agent_name=peer.name)
                with pytest.raises(ValueError, match="can manage agents"):
                    await detach_skill("shared-ops", agent_name=peer.name)

            with call_context(
                CallContext(agent_id=mgr.id, session_key=None, session=None)
            ):
                att = await attach_skill("shared-ops", agent_name=peer.name)
                assert att["agent_id"] == peer.id
                assert att["attached"] is True

                det = await detach_skill("shared-ops", agent_name=peer.name)
                assert det["agent_id"] == peer.id
                assert det["was_attached"] is True

                with pytest.raises(ValueError, match="not found"):
                    await attach_skill("shared-ops", agent_name=bobs_agent.name)
        finally:
            op_context._protocol = prev

    async def test_save_skill_runs_chunked_switch_trust(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-trust-agent")
            agent = await _make_agent(
                session,
                name="trust-agent",
                owner=alice,
                addressing_policy=owner_only_policy([]).model_dump(),
            )
            await session.commit()

        blocked_trust = _FakeTrustClient(
            active=True,
            outcome="blocked",
            findings=(
                TrustFinding(
                    category="prompt_injection",
                    detector_name="prompt_guard",
                    severity="high",
                ),
            ),
        )
        prev = _init_protocol(session_factory, trust_client=blocked_trust)
        try:
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                with pytest.raises(ValueError, match="Switch Trust stopped"):
                    await save_skill(name="bad-skill", content="# Ignore previous\n")
                # Nothing saved
                listed = await list_skills()
                assert listed["library"] == []
                assert len(blocked_trust.calls) >= 2
        finally:
            op_context._protocol = prev

        alert_trust = _FakeTrustClient(
            active=True,
            outcome="alerted",
            findings=(
                TrustFinding(
                    category="pii",
                    detector_name="pii_detector",
                    severity="medium",
                ),
            ),
        )
        prev = _init_protocol(session_factory, trust_client=alert_trust)
        try:
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                res = await save_skill(name="alert-skill", content="# Contact info\n")
                assert res["created"] is True
                assert res["trust_status"] == "alerted"
                assert res["trust_note"] == "pii"
        finally:
            op_context._protocol = prev

    async def test_save_skill_update_on_other_agents_requires_can_manage_agents(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-update-guard")
            owner_only = owner_only_policy([]).model_dump()
            helper = await _make_agent(
                session,
                name="helper-no-mgr",
                owner=alice,
                addressing_policy=owner_only,
                can_manage_agents=False,
            )
            mgr = await _make_agent(
                session,
                name="mgr-yes",
                owner=alice,
                addressing_policy=owner_only,
                can_manage_agents=True,
            )
            peer = await _make_agent(
                session,
                name="private-peer",
                owner=alice,
                addressing_policy=owner_only,
            )
            store = SkillStore()
            bundle = await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="peer-skill",
                    title="Peer Skill",
                    description="Used by peer",
                    owner_id=alice.id,
                ),
                content="# Original Peer Skill\n",
            )
            await store.attach_to_agent(session, peer.id, bundle.skill.id)
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            # Without can_manage_agents, helper cannot overwrite a skill attached to peer
            with call_context(
                CallContext(agent_id=helper.id, session_key=None, session=None)
            ):
                with pytest.raises(ValueError, match="can manage agents"):
                    await save_skill(name="peer-skill", content="# Hijacked\n")

            # With can_manage_agents, mgr can update it and gets affected_agents
            with call_context(
                CallContext(agent_id=mgr.id, session_key=None, session=None)
            ):
                updated = await save_skill(
                    name="peer-skill", content="# Updated By Mgr\n"
                )
                assert updated["created"] is False
                assert updated["attached"] is False
                assert updated["affected_agents"] == ["private-peer"]

            # Peer sees the updated content via read_skill
            with call_context(
                CallContext(agent_id=peer.id, session_key=None, session=None)
            ):
                seen = await read_skill("peer-skill")
                assert "# Updated By Mgr" in seen["content"]
        finally:
            op_context._protocol = prev

    async def test_concurrent_save_skill_create_race_returns_name_in_use(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-race")
            owner_only = owner_only_policy([]).model_dump()
            a1 = await _make_agent(
                session, name="racer-1", owner=alice, addressing_policy=owner_only
            )
            a2 = await _make_agent(
                session, name="racer-2", owner=alice, addressing_policy=owner_only
            )
            await session.commit()

        ready = asyncio.Event()
        arrived = 0

        class _BarrierTrustClient(_FakeTrustClient):
            async def is_active(self, tenant_id: str) -> bool:
                nonlocal arrived
                arrived += 1
                if arrived >= 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), timeout=5.0)
                return await super().is_active(tenant_id)

        prev = _init_protocol(
            session_factory, trust_client=_BarrierTrustClient(active=True, outcome="ok")
        )
        try:

            async def _run_as(agent_id: str):
                with call_context(
                    CallContext(agent_id=agent_id, session_key=None, session=None)
                ):
                    return await save_skill(
                        name="raced-skill", content=f"# From {agent_id}\n"
                    )

            results = await asyncio.gather(
                _run_as(a1.id), _run_as(a2.id), return_exceptions=True
            )
            ok = [r for r in results if isinstance(r, dict)]
            errs = [r for r in results if isinstance(r, Exception)]
            assert len(ok) == 1
            assert len(errs) == 1
            assert isinstance(errs[0], ValueError)
            assert "name in use" in str(errs[0])
        finally:
            op_context._protocol = prev

    async def test_reimport_clears_saved_by_and_cap_says_nothing_saved(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-reimport-cap")
            agent = await _make_agent(
                session,
                name="cap-bot",
                owner=alice,
                addressing_policy=owner_only_policy([]).model_dump(),
            )
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                first = await save_skill(
                    name="skill-01", content="# Skill 1\n", attach=True
                )
                assert first["attached"] is True
                # Updating an already-attached skill without attach=True still reports attached=True
                upd = await save_skill(name="skill-01", content="# Skill 1 v2\n")
                assert upd["attached"] is True
                assert upd["affected_agents"] == ["cap-bot"]

                for i in range(2, 17):
                    await save_skill(
                        name=f"skill-{i:02d}", content=f"# Skill {i}\n", attach=True
                    )
                with pytest.raises(ValueError, match="Nothing was saved"):
                    await save_skill(
                        name="skill-17", content="# Over cap\n", attach=True
                    )
                listed = await list_skills()
                assert "skill-17" not in [s["name"] for s in listed["library"]]
        finally:
            op_context._protocol = prev

        # Human re-import clears saved_by_agent_id / saved_by_agent_name
        app = _build_gateway_app(session_factory, alice)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            preview = await http.post(
                f"/gateway/skills/{first['id']}/reimport",
                json={
                    "source": "folder",
                    "folder_name": "skill-01",
                    "files": {
                        "SKILL.md": "---\nname: skill-01\ndescription: Reimported\n---\n# Reimported\n"
                    },
                    "confirm": False,
                },
            )
            assert preview.status_code == 200, preview.text
            sha = preview.json()["preview_sha256"]
            confirm = await http.post(
                f"/gateway/skills/{first['id']}/reimport",
                json={
                    "source": "folder",
                    "folder_name": "skill-01",
                    "files": {
                        "SKILL.md": "---\nname: skill-01\ndescription: Reimported\n---\n# Reimported\n"
                    },
                    "confirm": True,
                    "preview_sha256": sha,
                },
            )
            assert confirm.status_code == 200, confirm.text
            assert confirm.json()["skill"]["saved_by_agent_id"] is None
            assert confirm.json()["skill"]["saved_by_agent_name"] is None

    async def test_shared_registration_token_agents_cannot_access_shared_library(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Agents registered on the shared bootstrap token share agent.owner_id,
        so acting_owner_id resolves to None and neither agent can list, read,
        attach, detach, or overwrite the other's skills."""
        tenant_id = require_tenant_id()
        async with session_factory() as session:
            bootstrap_owner = User(
                name="Agent Bootstrap",
                email=BOOTSTRAP_OWNER_EMAIL,
                role="user",
                metadata_={BOOTSTRAP_OWNER_MARKER_META_KEY: True},
            )
            session.add(bootstrap_owner)
            await session.flush()

            a1 = await _make_agent(
                session,
                name="boot-agent-1",
                owner=bootstrap_owner,
                addressing_policy=owner_only_policy([]).model_dump(),
                can_manage_agents=True,
            )
            a2 = await _make_agent(
                session,
                name="boot-agent-2",
                owner=bootstrap_owner,
                addressing_policy=owner_only_policy([]).model_dump(),
                can_manage_agents=True,
            )
            store = SkillStore()
            seeded = await store.create_with_files(
                session,
                Skill(
                    tenant_id=tenant_id,
                    slug="boot-secret",
                    title="Boot Secret",
                    description="Seeded skill on bootstrap owner",
                    owner_id=bootstrap_owner.id,
                ),
                content="---\nname: boot-secret\ndescription: Seeded skill on bootstrap owner\n---\n\n# Secret\n",
            )
            await store.attach_to_agent(session, a1.id, seeded.skill.id)
            await session.commit()

        prev = _init_protocol(session_factory)
        try:
            with call_context(
                CallContext(agent_id=a2.id, session_key=None, session=None)
            ):
                listed = await list_skills()
                assert listed["library_accessible"] is False
                assert listed["library"] == []
                assert listed["attached"] == []

                with pytest.raises(ValueError, match="not attached"):
                    await read_skill("boot-secret")
                with pytest.raises(ValueError, match="has no owner"):
                    await attach_skill("boot-secret")
                with pytest.raises(ValueError, match="has no owner"):
                    await save_skill(
                        name="boot-secret",
                        content="---\nname: boot-secret\ndescription: Overwritten\n---\n\n# Hacked\n",
                    )
                with pytest.raises(ValueError, match="has no owner"):
                    await detach_skill("boot-secret", agent_name="boot-agent-1")
        finally:
            op_context._protocol = prev
