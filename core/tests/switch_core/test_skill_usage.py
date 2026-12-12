"""Tests for PR 3: skill load usage analytics, Amplitude telemetry, and gateway fields."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    ApiKey,
    Client,
    Skill,
    SkillUsageDaily,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_config,
    get_session,
    get_session_factory,
    get_trust_client,
    get_user_store,
)
from switch_core.gateway.skills import router as skills_router
from switch_core.session_activity.service import AgentSessionActivityService
from switch_core.telemetry.catalogue import validate as validate_telemetry_event
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.skills import record_skill_load
from switch_core.tenant_context import bind_tenant_id, unbind_tenant_id
from switch_core.trust.client import NullTrustClient
from tests.switch_core.gateway.agent_route_harness import add_user
from tests.telemetry_records import RecordingSink


class _CapturingTelemetry:
    """Minimal telemetry double that validates every event against the real catalogue."""

    enabled = True

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit_as(self, event: str, attribution: Any, **properties: Any) -> None:
        validate_telemetry_event(event, properties)
        self.events.append((event, dict(properties)))


async def _make_agent(
    session: AsyncSession,
    *,
    name: str,
    owner: User,
    provider: str | None = "claude",
    built_in_skills: list[dict[str, Any]] | None = None,
    known_agent_type: str | None = None,
) -> Agent:
    tenant_id = require_tenant_id()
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
        display_name=name,
        type="agent",
    )
    session.add_all([api_key, client])
    await session.flush()
    connector_label = (
        "OpenCode CLI"
        if (provider == "opencode" or known_agent_type == "opencode")
        else "Claude Code"
    )
    agent = Agent(
        name=name,
        description="",
        agent_type="always_on",
        connector_type=connector_label,
        integration_profile="mcp",
        owner_id=owner.id,
        client_id=client.id,
        api_key_id=api_key.id,
        addressing_policy=owner_only_policy([]).model_dump(),
        metadata_=(
            {"known_agent_type": known_agent_type}
            if known_agent_type is not None
            else None
        ),
    )
    session.add(agent)
    await session.flush()
    if provider is not None:
        defn = AgentDefinition(
            tenant_id=tenant_id,
            agent_id=agent.id,
            owner_id=owner.id,
            revision=1,
            desired_state="running",
            definition={
                "provider": provider,
                "skills": built_in_skills or [],
            },
        )
        session.add(defn)
        await session.flush()
    return agent


def _build_gateway_app(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
) -> FastAPI:
    app = FastAPI()
    app.include_router(skills_router, prefix="/gateway")

    async def _get_session():
        async with tenant_session(session_factory, require_tenant_id()) as session:
            yield session

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_session] = _get_session
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_user_store] = lambda: UserStore()
    app.dependency_overrides[get_agent_store] = lambda: AgentStore()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(feature_flags={})
    app.dependency_overrides[get_trust_client] = lambda: NullTrustClient()
    return app


class TestSkillUsageAnalytics:
    async def test_store_atomic_upsert_window_and_batched_queries(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
        old_day = now - timedelta(days=30)  # 31st day -> outside 30-day window
        edge_day = now - timedelta(days=29)  # 30th day -> inside 30-day window

        async with session_factory() as session:
            alice = await add_user(session, name="usage-store-alice")
            a1 = await _make_agent(session, name="usage-a1", owner=alice)
            a2 = await _make_agent(session, name="usage-a2", owner=alice)
            store = SkillStore()
            s1 = await store.create_with_files(
                session,
                Skill(
                    tenant_id=tenant_id,
                    slug="release-checklist",
                    title="Release Checklist",
                    description="Steps before release",
                    owner_id=alice.id,
                ),
                content="---\nname: release-checklist\ndescription: Steps before release\n---\n\n# Steps\n",
            )
            await session.commit()

        usage_store = SkillUsageStore()

        # Concurrent increments on the same (skill, agent, day, route)
        async def _inc() -> None:
            async with tenant_session(session_factory, tenant_id) as s, s.begin():
                await usage_store.record_load(
                    s,
                    tenant_id=tenant_id,
                    skill_id=s1.skill.id,
                    agent_id=a1.id,
                    delivery_route="mcp_read_skill",
                    used_at=now,
                )

        await asyncio.gather(_inc(), _inc(), _inc())

        async with tenant_session(session_factory, tenant_id) as s, s.begin():
            # Inside window (day 30) on a2
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a2.id,
                delivery_route="native_claude",
                used_at=edge_day,
            )
            # Outside window (day 31) on a2 -> excluded from 30-day sum
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a2.id,
                delivery_route="native_claude",
                used_at=old_day,
            )
            # Future date -> excluded by upper bound (usage_date <= today)
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a2.id,
                delivery_route="native_claude",
                used_at=now + timedelta(days=5),
            )

        async with tenant_session(session_factory, tenant_id) as s:
            totals = await usage_store.usage_for_skills(s, [s1.skill.id], now=now)
            assert totals[s1.skill.id].load_count == 4
            assert totals[s1.skill.id].last_used_at == now

            by_agent = await usage_store.usage_for_skill_by_agent(
                s, s1.skill.id, now=now
            )
            assert by_agent[a1.id].load_count == 3
            assert by_agent[a1.id].last_used_at == now
            assert by_agent[a2.id].load_count == 1
            assert by_agent[a2.id].last_used_at == edge_day

            for_a2 = await usage_store.usage_for_agent_skills(
                s, a2.id, [s1.skill.id], now=now
            )
            assert for_a2[s1.skill.id].load_count == 1

    async def test_read_skill_counts_only_main_file_and_survives_usage_failure(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        async with session_factory() as session:
            alice = await add_user(session, name="usage-read-alice")
            agent = await _make_agent(
                session,
                name="read-bot",
                owner=alice,
                provider="codex",
                built_in_skills=[
                    {
                        "name": "built-in-guide",
                        "content": "---\nname: built-in-guide\ndescription: Built in\n---\n\n# Built in\n",
                    }
                ],
            )
            store = SkillStore()
            bundle = await store.create_with_files(
                session,
                Skill(
                    tenant_id=tenant_id,
                    slug="deploy-notes",
                    title="Deploy Notes",
                    description="How to deploy",
                    owner_id=alice.id,
                ),
                content="---\nname: deploy-notes\ndescription: How to deploy\n---\n\n# Deploy\n",
                files={"references/guide.md": "# Guide\n"},
            )
            await store.attach_to_agent(session, agent.id, bundle.skill.id)
            await session.commit()

        telemetry = _CapturingTelemetry()
        prev = op_context._protocol
        op_context._protocol = SimpleNamespace(
            session_factory=session_factory,
            telemetry=telemetry,
        )  # type: ignore[assignment]
        try:
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                # 1. SKILL.md read -> counted + Amplitude event emitted
                res_main = await read_skill("deploy-notes")
                assert res_main["path"] == "SKILL.md"

                # 2. Companion file read -> NOT counted, NO event
                res_comp = await read_skill("deploy-notes", path="references/guide.md")
                assert res_comp["path"] == "references/guide.md"

                # 3. Built-in skill read -> system event emitted, NO skill_usage_daily row
                res_sys = await read_skill("built-in-guide")
                assert res_sys["path"] == "SKILL.md"

                # 4. Usage DB write failure -> read_skill STILL succeeds!
                with patch.object(
                    SkillUsageStore,
                    "record_load",
                    side_effect=RuntimeError("simulated db failure"),
                ):
                    res_fail_ok = await read_skill("deploy-notes")
                    assert res_fail_ok["path"] == "SKILL.md"
        finally:
            op_context._protocol = prev

        # Verify DB count is exactly 1 (main read only, not companion, not failed write)
        async with tenant_session(session_factory, tenant_id) as s:
            stats = await SkillUsageStore().usage_for_skills(s, [bundle.skill.id])
            assert stats[bundle.skill.id].load_count == 1

        # Verify telemetry payloads: closed enums only, zero slugs/names/content/ids
        assert len(telemetry.events) == 2
        assert telemetry.events[0] == (
            "skill_loaded",
            {
                "skill_origin": "library",
                "provider": "codex",
                "delivery_route": "mcp_read_skill",
            },
        )
        assert telemetry.events[1] == (
            "skill_loaded",
            {
                "skill_origin": "system",
                "provider": "codex",
                "delivery_route": "mcp_read_skill",
            },
        )

    async def test_session_activity_native_claude_and_opencode_and_unhappy_paths(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime.now(UTC)

        async with session_factory() as session:
            alice = await add_user(session, name="usage-native-alice")
            claude_agent = await _make_agent(
                session, name="claude-bot", owner=alice, provider="claude"
            )
            opencode_agent = await _make_agent(
                session,
                name="opencode-bot",
                owner=alice,
                provider=None,
                known_agent_type="opencode",
            )
            store = SkillStore()
            skill_bundle = await store.create_with_files(
                session,
                Skill(
                    tenant_id=tenant_id,
                    slug="caveman",
                    title="Caveman",
                    description="Short replies",
                    owner_id=alice.id,
                ),
                content="---\nname: caveman\ndescription: Short replies\n---\n\n# Caveman\n",
            )
            await store.attach_to_agent(session, claude_agent.id, skill_bundle.skill.id)
            await store.attach_to_agent(
                session, opencode_agent.id, skill_bundle.skill.id
            )
            await session.commit()

        telemetry = _CapturingTelemetry()
        svc = AgentSessionActivityService(
            session_factory,
            telemetry,  # type: ignore[arg-type]
        )

        # 1. Running (in-progress) -> NOT counted
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-1",
            kind="tool-activity",
            revision=1,
            status="in-progress",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 2. Failed -> NOT counted
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-fail",
            kind="tool-activity",
            revision=1,
            status="failed",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 2b. Subagent item titled "Skill: caveman" -> NOT counted (S2)
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-subagent",
            kind="tool-activity",
            subagent=True,
            revision=1,
            status="completed",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 3. Transition in-progress -> completed (even with far-future client occurred_at, S1 uses server time!)
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-1",
            kind="tool-activity",
            revision=2,
            status="completed",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now + timedelta(days=200),
            usage=[],
        )
        # 4. Duplicate completed update (higher revision) -> NOT counted again!
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-1",
            kind="tool-activity",
            revision=3,
            status="completed",
            title="Skill: caveman",
            text="updated output",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 5. OpenCode native skill completion -> counted as native_opencode
        await svc.report_item(
            opencode_agent.id,
            "sess-2",
            turn_id="t-2",
            item_id="tool-oc-1",
            kind="tool-activity",
            revision=1,
            status="completed",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 6. Local skill not attached -> local origin event, zero DB row
        await svc.report_item(
            claude_agent.id,
            "sess-1",
            turn_id="t-1",
            item_id="tool-local",
            kind="tool-activity",
            revision=1,
            status="completed",
            title="Skill: host-only-skill",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=now,
            usage=[],
        )
        # 7. Usage write failure -> report_item still returns True!
        with patch.object(
            SkillUsageStore,
            "record_load",
            side_effect=RuntimeError("db blip"),
        ):
            moved = await svc.report_item(
                claude_agent.id,
                "sess-1",
                turn_id="t-1",
                item_id="tool-err",
                kind="tool-activity",
                revision=1,
                status="completed",
                title="Skill: caveman",
                text="",
                command_id=None,
                room_id=None,
                thread_id=None,
                message_id=None,
                occurred_at=now,
                usage=[],
            )
            assert moved is True

        # Verify DB rows & gateway responses
        async with tenant_session(session_factory, tenant_id) as s:
            rows = list(
                (
                    await s.execute(
                        select(SkillUsageDaily).where(
                            SkillUsageDaily.tenant_id == tenant_id,
                            SkillUsageDaily.skill_id == skill_bundle.skill.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            routes = {(r.agent_id, r.delivery_route): r.load_count for r in rows}
            assert routes == {
                (claude_agent.id, "native_claude"): 1,
                (opencode_agent.id, "native_opencode"): 1,
            }

        assert telemetry.events == [
            (
                "skill_loaded",
                {
                    "skill_origin": "library",
                    "provider": "claude",
                    "delivery_route": "native_claude",
                },
            ),
            (
                "skill_loaded",
                {
                    "skill_origin": "library",
                    "provider": "opencode",
                    "delivery_route": "native_opencode",
                },
            ),
            (
                "skill_loaded",
                {
                    "skill_origin": "local",
                    "provider": "claude",
                    "delivery_route": "native_claude",
                },
            ),
        ]

        # Verify Gateway endpoints expose usage_30d_count + last_used_at
        app = _build_gateway_app(session_factory, alice)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            list_resp = await http.get("/gateway/skills")
            assert list_resp.status_code == 200
            summary = list_resp.json()[0]
            assert summary["usage_30d_count"] == 2
            assert summary["last_used_at"] is not None

            detail_resp = await http.get(f"/gateway/skills/{skill_bundle.skill.id}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["usage_30d_count"] == 2
            assert detail["last_used_at"] is not None
            per_agent = {a["id"]: a for a in detail["attached_agents"]}
            assert per_agent[claude_agent.id]["usage_30d_count"] == 1
            assert per_agent[opencode_agent.id]["usage_30d_count"] == 1

            agent_skills_resp = await http.get(
                f"/gateway/agents/{claude_agent.id}/skills"
            )
            assert agent_skills_resp.status_code == 200
            agent_skill_row = agent_skills_resp.json()[0]
            assert agent_skill_row["usage_30d_count"] == 1
            assert agent_skill_row["attached_at"] is not None

            # S4: re-import response carries usage_30d_count, last_used_at, and per-agent counts
            reimport_payload = {
                "source": "folder",
                "folder_name": "caveman",
                "files": {
                    "SKILL.md": "---\nname: caveman\ndescription: Short replies v2\n---\n\n# Caveman v2\n"
                },
                "confirm": False,
            }
            preview_resp = await http.post(
                f"/gateway/skills/{skill_bundle.skill.id}/reimport",
                json=reimport_payload,
            )
            assert preview_resp.status_code == 200, preview_resp.text
            confirm_resp = await http.post(
                f"/gateway/skills/{skill_bundle.skill.id}/reimport",
                json={
                    **reimport_payload,
                    "confirm": True,
                    "preview_sha256": preview_resp.json()["preview_sha256"],
                },
            )
            assert confirm_resp.status_code == 200, confirm_resp.text
            reimported_skill = confirm_resp.json()["skill"]
            assert reimported_skill["usage_30d_count"] == 2
            assert reimported_skill["last_used_at"] is not None
            reimported_agents = {
                a["id"]: a for a in reimported_skill["attached_agents"]
            }
            assert reimported_agents[claude_agent.id]["usage_30d_count"] == 1
            assert reimported_agents[opencode_agent.id]["usage_30d_count"] == 1

    async def test_cross_tenant_skill_is_never_counted_in_another_tenant(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_a = require_tenant_id()
        tenant_b_id = str(uuid.uuid4())
        async with session_factory() as session:
            alice = await add_user(session, name="usage-t-alice")
            bob = await add_user(session, name="usage-t-bob")
            session.add(
                Tenant(
                    id=tenant_b_id,
                    name="Tenant B Usage",
                    slug=f"tenant-b-{uuid.uuid4().hex[:6]}",
                )
            )
            await session.flush()
            agent_a = await _make_agent(session, name="t-agent-a", owner=alice)
            await session.commit()

        # Create a skill with slug "shared-slug" ONLY in tenant B
        async with tenant_session(session_factory, tenant_b_id) as sb, sb.begin():
            sb_bundle = await SkillStore().create_with_files(
                sb,
                Skill(
                    tenant_id=tenant_b_id,
                    slug="shared-slug",
                    title="Tenant B Skill",
                    description="Belongs to tenant B",
                    owner_id=bob.id,
                ),
                content="---\nname: shared-slug\ndescription: Belongs to tenant B\n---\n\n# B\n",
            )

        # Agent in tenant A loads "shared-slug" -> classified as local, zero rows in tenant A or B
        telemetry = _CapturingTelemetry()
        await record_skill_load(
            session_factory,
            telemetry,  # type: ignore[arg-type]
            tenant_id=tenant_a,
            agent_id=agent_a.id,
            slug="shared-slug",
        )
        assert telemetry.events == [
            (
                "skill_loaded",
                {
                    "skill_origin": "local",
                    "provider": "claude",
                    "delivery_route": "native_claude",
                },
            )
        ]
        async with tenant_session(session_factory, tenant_b_id) as sb:
            stats_b = await SkillUsageStore().usage_for_skills(sb, [sb_bundle.skill.id])
            assert stats_b == {}

        # Also prove real TelemetryService.emit_as produces an Amplitude record with zero PII/slugs/IDs
        sink = RecordingSink()
        tsvc = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id="deployment-uuid",
            version="0.33.3",
            telemetry_environment="prod",
            telemetry_internal=False,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(range(32))),
        )
        tok = bind_tenant_id(tenant_a)
        try:
            await record_skill_load(
                session_factory,
                tsvc,
                tenant_id=tenant_a,
                agent_id=agent_a.id,
                slug="shared-slug",
            )
        finally:
            unbind_tenant_id(tok)
        assert len(sink.sent) == 1
        rec = sink.sent[0]
        assert rec.name == "switch_core.skill_loaded"
        assert rec.properties["skill_origin"] == "local"
        assert rec.properties["provider"] == "claude"
        assert rec.properties["delivery_route"] == "native_claude"
        raw_record = repr(rec)
        assert "shared-slug" not in raw_record
        assert agent_a.id not in raw_record
        assert sb_bundle.skill.id not in raw_record
        assert alice.id not in raw_record
