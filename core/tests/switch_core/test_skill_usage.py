"""Tests for PR 3: skill load usage analytics, telemetry events, and gateway fields."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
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
from switch_core.db.stores.server_settings_store import (
    SKILL_USAGE_COUNTED_SINCE_KEY,
    ServerSettingsStore,
)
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
from switch_core.telemetry import skills as telemetry_skills
from switch_core.telemetry.catalogue import validate as validate_telemetry_event
from switch_core.telemetry.skills import record_skill_load
from switch_core.trust.client import NullTrustClient
from tests.switch_core.gateway.agent_route_harness import add_user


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


async def _make_skill(
    session: AsyncSession,
    *,
    owner: User,
    slug: str,
    title: str | None = None,
    description: str = "Test skill",
    files: dict[str, str] | None = None,
):
    tenant_id = require_tenant_id()
    return await SkillStore().create_with_files(
        session,
        Skill(
            tenant_id=tenant_id,
            slug=slug,
            title=title or slug,
            description=description,
            owner_id=owner.id,
        ),
        content=f"---\nname: {slug}\ndescription: {description}\n---\n\n# {slug}\n",
        files=files,
    )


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


class TestSkillUsageStore:
    async def test_concurrent_upserts_sum_atomically(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)

        async with session_factory() as session:
            alice = await add_user(session, name="usage-conc-alice")
            a1 = await _make_agent(session, name="usage-conc-a1", owner=alice)
            s1 = await _make_skill(session, owner=alice, slug="release-checklist")
            await session.commit()

        usage_store = SkillUsageStore()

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

        async with tenant_session(session_factory, tenant_id) as s:
            totals = await usage_store.usage_for_skills(s, [s1.skill.id], now=now)
            assert totals[s1.skill.id].load_count == 3
            assert totals[s1.skill.id].last_used_at == now

    async def test_30_day_window_bounds_and_batched_queries(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
        edge_day = now - timedelta(days=29)  # 30th day -> inside window
        old_day = now - timedelta(days=30)  # 31st day -> outside window

        async with session_factory() as session:
            alice = await add_user(session, name="usage-win-alice")
            a1 = await _make_agent(session, name="usage-win-a1", owner=alice)
            a2 = await _make_agent(session, name="usage-win-a2", owner=alice)
            s1 = await _make_skill(session, owner=alice, slug="window-skill")
            await session.commit()

        usage_store = SkillUsageStore()
        async with tenant_session(session_factory, tenant_id) as s, s.begin():
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a1.id,
                delivery_route="mcp_read_skill",
                used_at=now,
            )
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a2.id,
                delivery_route="native_claude",
                used_at=edge_day,
            )
            await usage_store.record_load(
                s,
                tenant_id=tenant_id,
                skill_id=s1.skill.id,
                agent_id=a2.id,
                delivery_route="native_claude",
                used_at=old_day,
            )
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
            assert totals[s1.skill.id].load_count == 2
            assert totals[s1.skill.id].last_used_at == now

            by_agent = await usage_store.usage_for_skill_by_agent(
                s, s1.skill.id, now=now
            )
            assert by_agent[a1.id].load_count == 1
            assert by_agent[a2.id].load_count == 1
            assert by_agent[a2.id].last_used_at == edge_day

            for_a2 = await usage_store.usage_for_agent_skills(
                s, a2.id, [s1.skill.id], now=now
            )
            assert for_a2[s1.skill.id].load_count == 1


class TestReadSkillUsage:
    async def test_counts_skill_md_only_and_classifies_built_in_as_system(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        async with session_factory() as session:
            alice = await add_user(session, name="usage-read-alice")
            # Cursor receives the progressive-disclosure read_skill index.
            agent = await _make_agent(
                session,
                name="cursor-bot",
                owner=alice,
                provider="cursor",
                built_in_skills=[
                    {
                        "name": "built-in-guide",
                        "content": "---\nname: built-in-guide\ndescription: Built in\n---\n\n# Built in\n",
                    }
                ],
            )
            bundle = await _make_skill(
                session,
                owner=alice,
                slug="deploy-notes",
                files={"references/guide.md": "# Guide\n"},
            )
            await SkillStore().attach_to_agent(session, agent.id, bundle.skill.id)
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
                res_main = await read_skill("deploy-notes")
                assert res_main["path"] == "SKILL.md"

                # Companion file read is not counted and emits no event.
                res_comp = await read_skill("deploy-notes", path="references/guide.md")
                assert res_comp["path"] == "references/guide.md"

                # Built-in skill emits system event with no DB row.
                res_sys = await read_skill("built-in-guide")
                assert res_sys["path"] == "SKILL.md"
        finally:
            op_context._protocol = prev

        async with tenant_session(session_factory, tenant_id) as s:
            stats = await SkillUsageStore().usage_for_skills(s, [bundle.skill.id])
            assert stats[bundle.skill.id].load_count == 1

        # Item 2: record_skill_load stamps usage_counted_since in server_settings
        async with session_factory() as s:
            setting = await ServerSettingsStore().get(s, SKILL_USAGE_COUNTED_SINCE_KEY)
            assert setting is not None
            assert isinstance(setting.value.get("started_at"), str)

        assert telemetry.events == [
            (
                "skill_loaded",
                {
                    "skill_origin": "library",
                    "provider": "cursor",
                    "delivery_route": "mcp_read_skill",
                },
            ),
            (
                "skill_loaded",
                {
                    "skill_origin": "system",
                    "provider": "cursor",
                    "delivery_route": "mcp_read_skill",
                },
            ),
        ]

    async def test_statement_timeout_drops_count_logs_one_warning_and_succeeds(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        tenant_id = require_tenant_id()
        async with session_factory() as session:
            alice = await add_user(session, name="usage-timeout-alice")
            agent = await _make_agent(
                session, name="timeout-bot", owner=alice, provider="cursor"
            )
            bundle = await _make_skill(session, owner=alice, slug="timeout-skill")
            await SkillStore().attach_to_agent(session, agent.id, bundle.skill.id)
            await session.commit()

        async def _slow_record_load(self, session: AsyncSession, **kwargs: Any) -> None:
            await session.execute(text("SELECT pg_sleep(0.25)"))

        telemetry = _CapturingTelemetry()
        prev = op_context._protocol
        op_context._protocol = SimpleNamespace(
            session_factory=session_factory,
            telemetry=telemetry,
        )  # type: ignore[assignment]
        try:
            with (
                caplog.at_level(logging.WARNING, logger="switch_core.telemetry.skills"),
                patch.object(
                    telemetry_skills,
                    "_STATEMENT_TIMEOUT_SQL",
                    text("SET LOCAL statement_timeout = '50ms'"),
                ),
                patch.object(SkillUsageStore, "record_load", _slow_record_load),
                call_context(
                    CallContext(agent_id=agent.id, session_key=None, session=None)
                ),
            ):
                res = await read_skill("timeout-skill")
                assert res["path"] == "SKILL.md"
        finally:
            op_context._protocol = prev

        # Count was dropped, request succeeded, and exactly one warning line without traceback.
        async with tenant_session(session_factory, tenant_id) as s:
            stats = await SkillUsageStore().usage_for_skills(s, [bundle.skill.id])
            assert stats == {}

        warnings = [
            r
            for r in caplog.records
            if r.name == "switch_core.telemetry.skills" and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert warnings[0].exc_info is None
        msg = warnings[0].getMessage()
        assert "Dropped skill load count" in msg
        assert "\n" not in msg
        assert "[SQL:" not in msg


class TestSessionActivitySkillUsage:
    async def test_native_claude_dedupes_ignores_non_completed_subagent_and_client_clock(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime.now(UTC)

        async with session_factory() as session:
            alice = await add_user(session, name="usage-claude-alice")
            claude_agent = await _make_agent(
                session, name="claude-bot", owner=alice, provider="claude"
            )
            bundle = await _make_skill(session, owner=alice, slug="caveman")
            await SkillStore().attach_to_agent(
                session, claude_agent.id, bundle.skill.id
            )
            await session.commit()

        telemetry = _CapturingTelemetry()
        svc = AgentSessionActivityService(
            session_factory,
            telemetry,  # type: ignore[arg-type]
        )

        common = dict(
            agent_id=claude_agent.id,
            session_id="sess-1",
            turn_id="t-1",
            kind="tool-activity",
            title="Skill: caveman",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            usage=[],
        )

        # In-progress, failed, and subagent items are never counted.
        await svc.report_item(
            **common,
            item_id="tool-1",
            revision=1,
            status="in-progress",
            occurred_at=now,
        )
        await svc.report_item(
            **common, item_id="tool-fail", revision=1, status="failed", occurred_at=now
        )
        await svc.report_item(
            **common,
            item_id="tool-sub",
            revision=1,
            status="completed",
            subagent=True,
            occurred_at=now,
        )
        # Transition to completed (with skewed client clock -> server UTC time used).
        await svc.report_item(
            **common,
            item_id="tool-1",
            revision=2,
            status="completed",
            occurred_at=now + timedelta(days=200),
        )
        # Duplicate completed revision -> not counted again.
        await svc.report_item(
            **common, item_id="tool-1", revision=3, status="completed", occurred_at=now
        )

        async with tenant_session(session_factory, tenant_id) as s:
            rows = list(
                (
                    await s.execute(
                        select(SkillUsageDaily).where(
                            SkillUsageDaily.tenant_id == tenant_id,
                            SkillUsageDaily.skill_id == bundle.skill.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
            assert rows[0].delivery_route == "native_claude"
            assert rows[0].load_count == 1
            assert rows[0].usage_date == datetime.now(UTC).date()

        assert telemetry.events == [
            (
                "skill_loaded",
                {
                    "skill_origin": "library",
                    "provider": "claude",
                    "delivery_route": "native_claude",
                },
            )
        ]

    async def test_native_opencode_and_local_unattached_skill(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime.now(UTC)

        async with session_factory() as session:
            alice = await add_user(session, name="usage-oc-alice")
            opencode_agent = await _make_agent(
                session,
                name="opencode-bot",
                owner=alice,
                provider=None,
                known_agent_type="opencode",
            )
            bundle = await _make_skill(session, owner=alice, slug="caveman")
            await SkillStore().attach_to_agent(
                session, opencode_agent.id, bundle.skill.id
            )
            await session.commit()

        telemetry = _CapturingTelemetry()
        svc = AgentSessionActivityService(
            session_factory,
            telemetry,  # type: ignore[arg-type]
        )

        await svc.report_item(
            opencode_agent.id,
            "sess-oc",
            turn_id="t-1",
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
        await svc.report_item(
            opencode_agent.id,
            "sess-oc",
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

        async with tenant_session(session_factory, tenant_id) as s:
            stats = await SkillUsageStore().usage_for_skills(s, [bundle.skill.id])
            assert stats[bundle.skill.id].load_count == 1

        # Item 2: record_skill_load stamps usage_counted_since in server_settings
        async with session_factory() as s:
            setting = await ServerSettingsStore().get(s, SKILL_USAGE_COUNTED_SINCE_KEY)
            assert setting is not None
            assert isinstance(setting.value.get("started_at"), str)

        assert telemetry.events == [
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
                    "provider": "opencode",
                    "delivery_route": "native_opencode",
                },
            ),
        ]


class TestGatewaySkillUsageResponses:
    async def test_gateway_returns_usage_counted_since_attached_at_and_iso_timestamps(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        tenant_id = require_tenant_id()
        now = datetime.now(UTC)

        async with session_factory() as session:
            alice = await add_user(session, name="usage-gw-alice")
            claude_agent = await _make_agent(
                session, name="gw-claude", owner=alice, provider="claude"
            )
            bundle = await _make_skill(session, owner=alice, slug="gw-skill")
            await SkillStore().attach_to_agent(
                session, claude_agent.id, bundle.skill.id
            )
            await SkillUsageStore().record_load(
                session,
                tenant_id=tenant_id,
                skill_id=bundle.skill.id,
                agent_id=claude_agent.id,
                delivery_route="native_claude",
                used_at=now,
            )
            await session.commit()

        app = _build_gateway_app(session_factory, alice)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            list_resp = await http.get("/gateway/skills")
            assert list_resp.status_code == 200
            summary = list_resp.json()[0]
            assert summary["usage_30d_count"] == 1
            assert summary["last_used_at"] is not None
            assert summary["usage_counted_since"] is not None
            assert "T" in summary["created_at"]
            assert "T" in summary["updated_at"]

            # Persisted in server_settings and stable across calls.
            detail_resp = await http.get(f"/gateway/skills/{bundle.skill.id}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["usage_30d_count"] == 1
            assert detail["usage_counted_since"] == summary["usage_counted_since"]
            assert "T" in detail["created_at"]

            agent_resp = await http.get(f"/gateway/agents/{claude_agent.id}/skills")
            assert agent_resp.status_code == 200
            row = agent_resp.json()[0]
            assert row["usage_30d_count"] == 1
            assert row["attached_at"] is not None
            assert row["usage_counted_since"] == summary["usage_counted_since"]

            # Re-import response preserves usage fields and usage_counted_since.
            reimport_payload = {
                "source": "folder",
                "folder_name": "gw-skill",
                "files": {
                    "SKILL.md": "---\nname: gw-skill\ndescription: Updated\n---\n\n# v2\n"
                },
                "confirm": False,
            }
            preview_resp = await http.post(
                f"/gateway/skills/{bundle.skill.id}/reimport",
                json=reimport_payload,
            )
            assert preview_resp.status_code == 200
            confirm_resp = await http.post(
                f"/gateway/skills/{bundle.skill.id}/reimport",
                json={
                    **reimport_payload,
                    "confirm": True,
                    "preview_sha256": preview_resp.json()["preview_sha256"],
                },
            )
            assert confirm_resp.status_code == 200
            reimported = confirm_resp.json()["skill"]
            assert reimported["usage_30d_count"] == 1
            assert reimported["usage_counted_since"] == summary["usage_counted_since"]

        async with session_factory() as session:
            setting = await ServerSettingsStore().get(
                session, SKILL_USAGE_COUNTED_SINCE_KEY
            )
            assert setting is not None
            assert setting.value["started_at"] == summary["usage_counted_since"]

    async def test_gateway_marks_codex_untracked_and_other_providers_tracked(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="usage-track-alice")
            codex_agent = await _make_agent(
                session, name="codex-bot", owner=alice, provider="codex"
            )
            claude_agent = await _make_agent(
                session, name="claude-bot", owner=alice, provider="claude"
            )
            cursor_agent = await _make_agent(
                session, name="cursor-bot", owner=alice, provider="cursor"
            )
            bundle = await _make_skill(session, owner=alice, slug="tracked-check")
            claude_only = await _make_skill(session, owner=alice, slug="claude-only")
            store = SkillStore()
            await store.attach_to_agent(session, codex_agent.id, bundle.skill.id)
            await store.attach_to_agent(session, claude_agent.id, bundle.skill.id)
            await store.attach_to_agent(session, cursor_agent.id, bundle.skill.id)
            await store.attach_to_agent(session, claude_agent.id, claude_only.skill.id)
            await session.commit()

        app = _build_gateway_app(session_factory, alice)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            list_by_id = {
                s["id"]: s for s in (await http.get("/gateway/skills")).json()
            }
            assert list_by_id[bundle.skill.id]["has_untracked_agents"] is True
            assert list_by_id[claude_only.skill.id]["has_untracked_agents"] is False

            detail_resp = await http.get(f"/gateway/skills/{bundle.skill.id}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["has_untracked_agents"] is True
            by_id = {a["id"]: a for a in detail["attached_agents"]}
            assert by_id[codex_agent.id]["usage_tracked"] is False
            assert by_id[claude_agent.id]["usage_tracked"] is True
            assert by_id[cursor_agent.id]["usage_tracked"] is True

            claude_only_detail = (
                await http.get(f"/gateway/skills/{claude_only.skill.id}")
            ).json()
            assert claude_only_detail["has_untracked_agents"] is False

            codex_skills = (
                await http.get(f"/gateway/agents/{codex_agent.id}/skills")
            ).json()
            assert codex_skills[0]["usage_tracked"] is False

            claude_skills = (
                await http.get(f"/gateway/agents/{claude_agent.id}/skills")
            ).json()
            assert claude_skills[0]["usage_tracked"] is True


class TestCrossTenantSkillUsage:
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

        async with tenant_session(session_factory, tenant_b_id) as sb, sb.begin():
            sb_bundle = await _make_skill(sb, owner=bob, slug="shared-slug")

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
