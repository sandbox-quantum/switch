"""Tests for PR 3: Library skill usage analytics (daily rollups, recording, telemetry, API)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import (
    AgentDefinition,
    Skill,
    SkillUsageDaily,
    Tenant,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.skills import (
    get_skill,
    list_agent_skills,
    list_skills,
)
from switch_core.session_activity.service import AgentSessionActivityService
from switch_core.telemetry.catalogue import TelemetryCatalogueError, validate
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()
_USAGE_STORE = SkillUsageStore()
_USER_STORE = UserStore()
_AGENT_STORE = AgentStore()


class _RecordingTelemetry:
    """Minimal TelemetryService double that validates against the real catalogue."""

    enabled = True

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, **properties: object) -> None:
        validate(event, properties)
        self.events.append((event, dict(properties)))


async def _seed_skill_and_agent(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    provider: str = "codex",
    slug: str = "release-checklist",
    with_companion: bool = True,
    with_system_skill: bool = False,
) -> tuple[str, str, str]:
    """Create a user, an agent with definition, and an attached Library skill.

    Returns ``(user_id, agent_id, skill_id)``.
    """
    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session, session.begin():
        user = await add_user(session, name=f"owner-{provider}-{slug}")
        agent = await add_agent(
            session,
            name=f"agent-{provider}-{slug}",
            owner_id=user.id,
            display_name=f"Agent {provider}",
        )
        definition: dict[str, object] = {
            "provider": provider,
            "instructions": "Be helpful.",
        }
        if with_system_skill:
            definition["skills"] = [
                {
                    "name": "builtin-guide",
                    "content": "---\nname: builtin-guide\ndescription: Built-in\n---\n# Guide\n",
                }
            ]
        session.add(
            AgentDefinition(
                tenant_id=tenant_id,
                agent_id=agent.id,
                owner_id=user.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition=definition,
            )
        )
        skill = Skill(
            tenant_id=tenant_id,
            slug=slug,
            title="Release checklist",
            description="Verify and tag a release.",
            owner_id=user.id,
            source_kind="manual",
        )
        files = {"references/guide.md": "# Companion\n"} if with_companion else {}
        bundle = await _SKILL_STORE.create_with_files(
            session,
            skill,
            content=f"---\nname: {slug}\ndescription: Verify and tag a release.\n---\n# Steps\n",
            files=files,
        )
        await _SKILL_STORE.attach_to_agent(session, agent.id, bundle.skill.id)
        return user.id, agent.id, bundle.skill.id


async def test_read_skill_counts_main_file_only_and_emits_closed_telemetry(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="codex",
        slug="read-usage-skill",
        with_companion=True,
        with_system_skill=True,
    )
    telemetry = _RecordingTelemetry()
    protocol = SimpleNamespace(session_factory=session_factory, telemetry=telemetry)
    init_operations_protocol(protocol)  # type: ignore[arg-type]

    with call_context(
        CallContext(agent_id=agent_id, session_key="test-session", session=None)
    ):
        # 1. Reading SKILL.md increments skill_usage_daily and emits skill_loaded.
        main = await read_skill("read-usage-skill")
        assert main["path"] == "SKILL.md"

        # 2. Reading a companion file must NOT count as a load.
        comp = await read_skill("read-usage-skill", path="references/guide.md")
        assert comp["path"] == "references/guide.md"

        # 3. Reading a built-in/system skill emits telemetry (origin=system) without DB row.
        sys_res = await read_skill("builtin-guide")
        assert sys_res["path"] == "SKILL.md"

    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session:
        rows = (
            (
                await session.execute(
                    select(SkillUsageDaily).where(
                        SkillUsageDaily.tenant_id == tenant_id,
                        SkillUsageDaily.skill_id == skill_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].agent_id == agent_id
        assert rows[0].delivery_route == "mcp_read_skill"
        assert rows[0].load_count == 1

    assert telemetry.events == [
        (
            "skill_loaded",
            {
                "skill_origin": "library",
                "provider": "codex",
                "delivery_route": "mcp_read_skill",
            },
        ),
        (
            "skill_loaded",
            {
                "skill_origin": "system",
                "provider": "codex",
                "delivery_route": "mcp_read_skill",
            },
        ),
    ]


@pytest.mark.parametrize(
    ("provider", "expected_route", "expected_runtime"),
    [
        ("claude", "native_claude", "claude-code"),
        ("opencode", "native_opencode", "opencode"),
    ],
)
async def test_session_activity_native_skill_load_transitions_only_once(
    session_factory: async_sessionmaker[AsyncSession],
    provider: str,
    expected_route: str,
    expected_runtime: str,
) -> None:
    _, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider=provider,
        slug=f"native-{provider}-skill",
        with_system_skill=True,
    )
    telemetry = _RecordingTelemetry()
    service = AgentSessionActivityService(
        session_factory,
        telemetry=telemetry,  # type: ignore[arg-type]
    )
    now = datetime.now(UTC)

    report_defaults: dict[str, object] = {
        "command_id": None,
        "room_id": None,
        "thread_id": None,
        "message_id": None,
        "usage": (),
    }
    # in-progress -> ignored
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="turn-1",
        item_id="item-1",
        kind="tool-activity",
        revision=1,
        status="in-progress",
        title=f"Skill: native-{provider}-skill",
        text="",
        occurred_at=now,
        **report_defaults,  # type: ignore[arg-type]
    )
    # failed -> ignored
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="turn-1",
        item_id="item-failed",
        kind="tool-activity",
        revision=1,
        status="failed",
        title=f"Skill: native-{provider}-skill",
        text="boom",
        occurred_at=now,
        **report_defaults,  # type: ignore[arg-type]
    )
    # transition in-progress -> completed -> counted ONCE
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="turn-1",
        item_id="item-1",
        kind="tool-activity",
        revision=2,
        status="completed",
        title=f"Skill: native-{provider}-skill",
        text="loaded",
        occurred_at=now + timedelta(seconds=1),
        **report_defaults,  # type: ignore[arg-type]
    )
    # duplicate completed revision -> NOT double-counted
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="turn-1",
        item_id="item-1",
        kind="tool-activity",
        revision=3,
        status="completed",
        title=f"Skill: native-{provider}-skill",
        text="loaded again",
        occurred_at=now + timedelta(seconds=2),
        **report_defaults,  # type: ignore[arg-type]
    )
    # local skill (not in Library or system skills) -> telemetry only, origin=local
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="turn-1",
        item_id="item-local",
        kind="tool-activity",
        revision=1,
        status="completed",
        title="Skill: some-local-disk-skill",
        text="",
        occurred_at=now + timedelta(seconds=3),
        **report_defaults,  # type: ignore[arg-type]
    )

    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session:
        summary = await _USAGE_STORE.summarize_for_skills(session, [skill_id])
        assert summary[skill_id].usage_30d_count == 1
        assert summary[skill_id].last_used_at is not None

    assert telemetry.events == [
        (
            "skill_loaded",
            {
                "skill_origin": "library",
                "provider": expected_runtime,
                "delivery_route": expected_route,
            },
        ),
        (
            "skill_loaded",
            {
                "skill_origin": "local",
                "provider": expected_runtime,
                "delivery_route": expected_route,
            },
        ),
    ]


async def test_30_day_window_cutoff_and_gateway_api_fields(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="codex",
        slug="window-test-skill",
    )
    now = datetime.now(UTC)
    old_ts = now - timedelta(days=35)
    recent_ts = now - timedelta(days=2)
    latest_ts = now - timedelta(hours=1)

    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session, session.begin():
        await _USAGE_STORE.record_load(
            session,
            skill_id=skill_id,
            agent_id=agent_id,
            delivery_route="mcp_read_skill",
            occurred_at=old_ts,
        )
        await _USAGE_STORE.record_load(
            session,
            skill_id=skill_id,
            agent_id=agent_id,
            delivery_route="mcp_read_skill",
            occurred_at=recent_ts,
        )
        await _USAGE_STORE.record_load(
            session,
            skill_id=skill_id,
            agent_id=agent_id,
            delivery_route="mcp_read_skill",
            occurred_at=latest_ts,
        )

    async with tenant_session(session_factory, tenant_id) as session:
        user = await _USER_STORE.get(session, user_id)
        assert user is not None

        listed = await list_skills(user=user, session=session, store=_SKILL_STORE)
        entry = next(s for s in listed if s.id == skill_id)
        assert entry.usage_30d_count == 2
        assert entry.last_used_at is not None

        detail = await get_skill(
            skill_id=skill_id,
            user=user,
            session=session,
            store=_SKILL_STORE,
            user_store=_USER_STORE,
        )
        assert detail.usage_30d_count == 2
        assert detail.last_used_at is not None
        assert len(detail.attached_agents) == 1
        assert detail.attached_agents[0].usage_30d_count == 2
        assert detail.attached_agents[0].last_used_at is not None

        agent_skills = await list_agent_skills(
            agent_id=agent_id,
            user=user,
            session=session,
            agent_store=_AGENT_STORE,
            store=_SKILL_STORE,
        )
        assert len(agent_skills) == 1
        assert agent_skills[0].usage_30d_count == 2
        assert agent_skills[0].last_used_at is not None
        assert agent_skills[0].attached_at is not None


async def test_usage_recording_failure_does_not_fail_read_skill(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, agent_id, _ = await _seed_skill_and_agent(
        session_factory,
        provider="codex",
        slug="resilient-read-skill",
    )
    protocol = SimpleNamespace(session_factory=session_factory, telemetry=None)
    init_operations_protocol(protocol)  # type: ignore[arg-type]

    async def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(SkillUsageStore, "record_load", _boom)

    with call_context(
        CallContext(agent_id=agent_id, session_key="test-session", session=None)
    ):
        result = await read_skill("resilient-read-skill")
        assert result["name"] == "resilient-read-skill"
        assert result["path"] == "SKILL.md"


async def test_skill_usage_tenant_isolation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="codex",
        slug="tenant-a-skill",
    )
    tenant_a = require_tenant_id()
    async with tenant_session(session_factory, tenant_a) as session, session.begin():
        await _USAGE_STORE.record_load(
            session,
            skill_id=skill_id,
            agent_id=agent_id,
            delivery_route="mcp_read_skill",
        )

    other_tenant_id = "tenant-b-skill-usage-isolation"
    async with session_factory() as session, session.begin():
        session.add(
            Tenant(
                id=other_tenant_id,
                slug=other_tenant_id,
                name="Tenant B",
            )
        )

    with tenant_scope(other_tenant_id):
        async with tenant_session(session_factory, other_tenant_id) as session:
            summary = await _USAGE_STORE.summarize_for_skills(session, [skill_id])
            assert summary == {}


def test_skill_loaded_catalogue_rejects_free_text_and_identifiers() -> None:
    validate(
        "skill_loaded",
        {
            "skill_origin": "library",
            "provider": "claude-code",
            "delivery_route": "native_claude",
        },
    )
    with pytest.raises(TelemetryCatalogueError):
        validate(
            "skill_loaded",
            {
                "skill_origin": "library",
                "provider": "claude-code",
                "delivery_route": "native_claude",
                "slug": "secret-skill-name",
            },
        )
    with pytest.raises(TelemetryCatalogueError):
        validate(
            "skill_loaded",
            {
                "skill_origin": "custom-free-text",
                "provider": "claude-code",
                "delivery_route": "native_claude",
            },
        )
