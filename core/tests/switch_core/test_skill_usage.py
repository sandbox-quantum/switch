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
    AgentSessionActivityItem,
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
from switch_core.telemetry.attribution import Attribution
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
        self.events: list[tuple[str, Attribution, dict[str, object]]] = []

    def emit_as(
        self, event: str, attribution: Attribution, **properties: object
    ) -> None:
        validate(event, properties)
        self.events.append((event, attribution, dict(properties)))


async def _seed_skill_and_agent(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    provider: str = "pi",
    slug: str = "release-checklist",
    with_companion: bool = True,
    with_system_skill: bool = False,
    clash_system_skill: bool = False,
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
        system_skills: list[dict[str, str]] = []
        if with_system_skill:
            system_skills.append(
                {
                    "name": "builtin-guide",
                    "content": "---\nname: builtin-guide\ndescription: Built-in\n---\n# Guide\n",
                }
            )
        if clash_system_skill:
            system_skills.append(
                {
                    "name": slug,
                    "content": f"---\nname: {slug}\ndescription: Built-in wins\n---\n# Built-in\n",
                }
            )
        if system_skills:
            definition["skills"] = system_skills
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


async def test_read_skill_counts_main_file_only_and_emits_attributed_telemetry(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="pi",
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
        main = await read_skill("read-usage-skill")
        assert main["path"] == "SKILL.md"

        comp = await read_skill("read-usage-skill", path="references/guide.md")
        assert comp["path"] == "references/guide.md"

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

    assert len(telemetry.events) == 2
    ev0, attr0, props0 = telemetry.events[0]
    assert ev0 == "skill_loaded"
    assert attr0.person == user_id
    assert attr0.on_behalf is True
    assert props0 == {
        "skill_origin": "library",
        "known_agent_type": "pi",
        "delivery_route": "mcp_read_skill",
    }
    ev1, attr1, props1 = telemetry.events[1]
    assert ev1 == "skill_loaded"
    assert attr1.person == user_id
    assert attr1.on_behalf is True
    assert props1 == {
        "skill_origin": "system",
        "known_agent_type": "pi",
        "delivery_route": "mcp_read_skill",
    }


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
    user_id, agent_id, skill_id = await _seed_skill_and_agent(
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
    # imported history turn -> ignored
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-1",
        turn_id="imported:cli-history-1",
        item_id="item-imported",
        kind="tool-activity",
        revision=1,
        status="completed",
        title=f"Skill: native-{provider}-skill",
        text="",
        occurred_at=now,
        **report_defaults,  # type: ignore[arg-type]
    )
    # transition in-progress -> completed (even with future host occurred_at!) -> counted ONCE with server time
    future_host_ts = now + timedelta(days=10)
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
        occurred_at=future_host_ts,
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
    # local skill -> telemetry only, origin=local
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
        # Server time used, never the host's +10d future occurred_at.
        assert summary[skill_id].last_used_at < now + timedelta(minutes=5)

    assert [
        (ev, attr.person, attr.on_behalf, props) for ev, attr, props in telemetry.events
    ] == [
        (
            "skill_loaded",
            user_id,
            True,
            {
                "skill_origin": "library",
                "known_agent_type": expected_runtime,
                "delivery_route": expected_route,
            },
        ),
        (
            "skill_loaded",
            user_id,
            True,
            {
                "skill_origin": "local",
                "known_agent_type": expected_runtime,
                "delivery_route": expected_route,
            },
        ),
    ]


async def test_builtin_name_clash_does_not_credit_library_skill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="claude",
        slug="clash-skill",
        clash_system_skill=True,
    )
    telemetry = _RecordingTelemetry()
    protocol = SimpleNamespace(session_factory=session_factory, telemetry=telemetry)
    init_operations_protocol(protocol)  # type: ignore[arg-type]

    with call_context(
        CallContext(agent_id=agent_id, session_key="test-clash", session=None)
    ):
        res = await read_skill("clash-skill")
        assert "# Built-in" in res["content"]

    service = AgentSessionActivityService(
        session_factory,
        telemetry=telemetry,  # type: ignore[arg-type]
    )
    await service.report_item(
        agent_id=agent_id,
        session_id="sess-clash",
        turn_id="turn-clash",
        item_id="item-clash",
        kind="tool-activity",
        revision=1,
        status="completed",
        title="Skill: clash-skill",
        text="",
        occurred_at=datetime.now(UTC),
        command_id=None,
        room_id=None,
        thread_id=None,
        message_id=None,
        usage=(),
    )

    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session:
        summary = await _USAGE_STORE.summarize_for_skills(session, [skill_id])
        assert summary == {}

    assert [props["skill_origin"] for _, _, props in telemetry.events] == [
        "system",
        "system",
    ]


async def test_30_day_window_bounds_and_gateway_api_codex_untracked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, claude_agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="claude",
        slug="window-test-skill",
    )
    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session, session.begin():
        codex_agent = await add_agent(
            session, name="codex-untracked-bot", owner_id=user_id
        )
        session.add(
            AgentDefinition(
                tenant_id=tenant_id,
                agent_id=codex_agent.id,
                owner_id=user_id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={"provider": "codex", "instructions": "Helpful."},
            )
        )
        await _SKILL_STORE.attach_to_agent(session, codex_agent.id, skill_id)
        codex_agent_id = codex_agent.id

    now = datetime.now(UTC)
    old_ts = now - timedelta(days=35)
    future_ts = now + timedelta(days=5)
    recent_ts = now - timedelta(days=2)
    latest_ts = now - timedelta(hours=1)

    async with tenant_session(session_factory, tenant_id) as session, session.begin():
        for ts in (old_ts, future_ts, recent_ts, latest_ts):
            await _USAGE_STORE.record_load(
                session,
                skill_id=skill_id,
                agent_id=claude_agent_id,
                delivery_route="native_claude",
                occurred_at=ts,
            )

    async with tenant_session(session_factory, tenant_id) as session:
        user = await _USER_STORE.get(session, user_id)
        assert user is not None

        listed = await list_skills(user=user, session=session, store=_SKILL_STORE)
        entry = next(s for s in listed if s.id == skill_id)
        # Both old (>30d) and future (+5d) rows are excluded.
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
        by_agent = {a.id: a for a in detail.attached_agents}
        assert by_agent[claude_agent_id].agent_usage_30d_count == 2
        assert by_agent[claude_agent_id].usage_tracked is True
        assert by_agent[codex_agent_id].agent_usage_30d_count == 0
        assert by_agent[codex_agent_id].usage_tracked is False

        claude_skills = await list_agent_skills(
            agent_id=claude_agent_id,
            user=user,
            session=session,
            agent_store=_AGENT_STORE,
            store=_SKILL_STORE,
        )
        assert claude_skills[0].usage_30d_count == 2
        assert claude_skills[0].agent_usage_30d_count == 2
        assert claude_skills[0].usage_tracked is True
        assert claude_skills[0].attached_at is not None

        codex_skills = await list_agent_skills(
            agent_id=codex_agent_id,
            user=user,
            session=session,
            agent_store=_AGENT_STORE,
            store=_SKILL_STORE,
        )
        assert codex_skills[0].usage_30d_count == 2
        assert codex_skills[0].agent_usage_30d_count == 0
        assert codex_skills[0].usage_tracked is False


async def test_usage_recording_failure_does_not_fail_read_or_step_and_still_emits(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, agent_id, _ = await _seed_skill_and_agent(
        session_factory,
        provider="claude",
        slug="resilient-read-skill",
    )
    telemetry = _RecordingTelemetry()
    protocol = SimpleNamespace(session_factory=session_factory, telemetry=telemetry)
    init_operations_protocol(protocol)  # type: ignore[arg-type]

    async def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(SkillUsageStore, "record_load", _boom)

    # 1. read_skill still succeeds and emits telemetry.
    with call_context(
        CallContext(agent_id=agent_id, session_key="test-session", session=None)
    ):
        result = await read_skill("resilient-read-skill")
        assert result["name"] == "resilient-read-skill"
        assert result["path"] == "SKILL.md"

    # 2. session_activity.report_item still persists the step and emits telemetry.
    service = AgentSessionActivityService(
        session_factory,
        telemetry=telemetry,  # type: ignore[arg-type]
    )
    moved = await service.report_item(
        agent_id=agent_id,
        session_id="sess-resilient",
        turn_id="turn-resilient",
        item_id="item-resilient",
        kind="tool-activity",
        revision=1,
        status="completed",
        title="Skill: resilient-read-skill",
        text="ok",
        occurred_at=datetime.now(UTC),
        command_id=None,
        room_id=None,
        thread_id=None,
        message_id=None,
        usage=(),
    )
    assert moved is True

    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session:
        saved = (
            await session.execute(
                select(AgentSessionActivityItem).where(
                    AgentSessionActivityItem.tenant_id == tenant_id,
                    AgentSessionActivityItem.agent_id == agent_id,
                    AgentSessionActivityItem.item_id == "item-resilient",
                )
            )
        ).scalar_one_or_none()
        assert saved is not None
        assert saved.status == "completed"

    assert len(telemetry.events) == 2


async def test_skill_usage_tenant_isolation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, agent_id, skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="pi",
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
            "known_agent_type": "claude-code",
            "delivery_route": "native_claude",
        },
    )
    with pytest.raises(TelemetryCatalogueError):
        validate(
            "skill_loaded",
            {
                "skill_origin": "library",
                "known_agent_type": "claude-code",
                "delivery_route": "native_claude",
                "slug": "secret-skill-name",
            },
        )
    with pytest.raises(TelemetryCatalogueError):
        validate(
            "skill_loaded",
            {
                "skill_origin": "custom-free-text",
                "known_agent_type": "claude-code",
                "delivery_route": "native_claude",
            },
        )


def test_skill_delivery_allowlist_matches_host_shared_config() -> None:
    """Hold core's `skill_delivery` allowlist in lockstep with `host/shared-config.ts`."""
    import re
    from pathlib import Path

    from switch_core.providers.registry import (
        agent_providers,
        tracked_skill_providers,
    )

    repo_root = Path(__file__).resolve().parents[3]
    shared_config = (
        repo_root / "console/packages/agent-providers/src/host/shared-config.ts"
    ).read_text(encoding="utf-8")

    file_only_match = re.search(
        r"FILE_ONLY_SKILL_PROVIDERS[^=]*=\s*new Set\(\[([^\]]*)\]\)", shared_config
    )
    native_match = re.search(
        r"NATIVE_SKILL_PROVIDERS[^=]*=\s*new Set\(\[([^\]]*)\]\)", shared_config
    )
    assert file_only_match is not None
    assert native_match is not None

    host_file_only = set(re.findall(r"'([^']+)'", file_only_match.group(1)))
    host_native = set(re.findall(r"'([^']+)'", native_match.group(1)))

    core_file_only = {p.id for p in agent_providers() if p.skill_delivery == "files"}
    core_native = {
        p.id
        for p in agent_providers()
        if p.skill_delivery in {"native_claude", "native_opencode"}
    }
    assert core_file_only == host_file_only
    assert core_native == host_native
    assert "codex" not in tracked_skill_providers()
    assert {"claude", "opencode", "pi"} <= tracked_skill_providers()


async def test_has_tracked_agents_on_codex_only_vs_mixed_skill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, codex_agent_id, codex_only_skill_id = await _seed_skill_and_agent(
        session_factory,
        provider="codex",
        slug="codex-only-skill",
    )
    tenant_id = require_tenant_id()
    async with tenant_session(session_factory, tenant_id) as session, session.begin():
        claude_agent = await add_agent(
            session, name="claude-mixed-bot", owner_id=user_id
        )
        session.add(
            AgentDefinition(
                tenant_id=tenant_id,
                agent_id=claude_agent.id,
                owner_id=user_id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Helpful."},
            )
        )
        mixed_skill = Skill(
            tenant_id=tenant_id,
            slug="mixed-agents-skill",
            title="Mixed agents skill",
            description="Attached to both Codex and Claude.",
            owner_id=user_id,
            source_kind="manual",
        )
        mixed_bundle = await _SKILL_STORE.create_with_files(
            session,
            mixed_skill,
            content="---\nname: mixed-agents-skill\ndescription: Mixed.\n---\n# Mixed\n",
        )
        await _SKILL_STORE.attach_to_agent(
            session, codex_agent_id, mixed_bundle.skill.id
        )
        await _SKILL_STORE.attach_to_agent(
            session, claude_agent.id, mixed_bundle.skill.id
        )
        mixed_skill_id = mixed_bundle.skill.id

    async with tenant_session(session_factory, tenant_id) as session:
        user = await _USER_STORE.get(session, user_id)
        assert user is not None
        listed = {
            s.id: s
            for s in await list_skills(user=user, session=session, store=_SKILL_STORE)
        }
        assert listed[codex_only_skill_id].attached_agents_count == 1
        assert listed[codex_only_skill_id].has_tracked_agents is False
        assert listed[mixed_skill_id].attached_agents_count == 2
        assert listed[mixed_skill_id].has_tracked_agents is True

        codex_detail = await get_skill(
            skill_id=codex_only_skill_id,
            user=user,
            session=session,
            store=_SKILL_STORE,
            user_store=_USER_STORE,
        )
        assert codex_detail.has_tracked_agents is False
        mixed_detail = await get_skill(
            skill_id=mixed_skill_id,
            user=user,
            session=session,
            store=_SKILL_STORE,
            user_store=_USER_STORE,
        )
        assert mixed_detail.has_tracked_agents is True
