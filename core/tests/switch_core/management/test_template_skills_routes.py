"""Route-level tests for template skills through /from-template-document, /from-template, and TemplateUpdates.run."""

from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import switch_core.management.template_updates as template_updates_module
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentDefinition,
    Skill,
    require_tenant_id,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.template_install_store import (
    NewInstallResource,
    TemplateInstallStore,
)
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import rooms as gateway_rooms
from switch_core.gateway.rooms import router as rooms_router
from switch_core.gateway.templates import router as templates_router
from switch_core.management.errors import ManagementError
from switch_core.management.schemas import stored_definition
from switch_core.management.template_updates import TemplateUpdates
from switch_core.official_templates import OfficialTemplate, official_templates
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    render_skill_markdown,
)
from switch_core.template_installs import agent_fields, fingerprint, render_plans
from switch_core.template_runs import TemplateAgents
from switch_core.template_skills import (
    compute_template_skill_sha256,
    format_template_sha,
    strip_inline_skills_from_plan,
)
from switch_core.trust.client import NullTrustClient, TrustCheckResult, TrustFinding
from switch_core.trust.skills import set_skills_trust_client
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    cookies_for,
    enroll_console,
)
from tests.switch_core.management.test_agent_operations import _NoRooms, _online

_SKILL_STORE = SkillStore()


class _BlockingTrust:
    def __init__(self) -> None:
        self.calls = 0

    async def is_active(self, tenant_id: str) -> bool:
        return True

    async def check(
        self, *, tenant_id: str, role: str, room_id: str, content: str
    ) -> TrustCheckResult:
        self.calls += 1
        if "BLOCK_ME" in content:
            return TrustCheckResult(
                outcome="blocked",
                policy_id="p1",
                policy_name="test",
                findings=(
                    TrustFinding(
                        category="secret", detector_name="secrets", severity="high"
                    ),
                ),
            )
        return TrustCheckResult(
            outcome="clean", policy_id="p1", policy_name="test", findings=()
        )


@pytest.fixture
async def harness(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Harness]:
    monkeypatch.setattr(gateway_rooms, "LISTEN_TIMEOUT_SECONDS", 0.1)
    h = build_harness(session_factory)
    h.gateway_app.include_router(rooms_router, prefix="/rooms")
    h.gateway_app.include_router(templates_router)
    h.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = lambda: (
        _NoRooms()
    )
    yield h


@pytest.fixture
async def http(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app),
        base_url="http://test",
    ) as client:
        yield client


async def test_from_template_document_attaches_skills_to_created_agent(
    harness: Harness, http: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "alice")
    controller = await enroll_console(harness, http, owner, name="alice-box")
    await _online(http, controller)

    async with harness.session_factory() as session:
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="named-lib",
                title="Named Lib",
                description="Owner skill",
                owner_id=owner.id,
            ),
            content="---\nname: named-lib\ndescription: Owner skill\n---\n# Lib\n",
            files={},
        )
        await session.commit()

    doc = """version: 2
resources:
  helper_slot:
    type: agent
    name: doc-skill-bot
    instructions: Help out.
    provider: claude
    machine: alice-box
    directory: "{$agents_dir}/{helper_slot.name}"
    addressing: owner
    skills:
      - named-lib
      - name: doc-inline
        title: Doc Inline
        description: From v2 doc
        content: "# Doc Inline\\n"
"""
    res = await http.post(
        "/gateway/rooms/from-template-document",
        json={"template": doc, "template_name": "doc-pack", "inputs": {}},
        cookies=cookies_for(owner),
    )
    assert res.status_code == 201, res.text
    agent_id = res.json()["created_agents"][0]["agent_id"]

    async with harness.session_factory() as session:
        attached = {
            s.slug for s in await _SKILL_STORE.list_agent_skills(session, agent_id)
        }
    assert attached == {"named-lib", "doc-inline"}


async def test_from_template_document_use_existing_resolution_and_invalid_422(
    harness: Harness, http: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "dana")
    controller = await enroll_console(harness, http, owner, name="dana-box")
    await _online(http, controller)

    async with harness.session_factory() as session:
        existing = await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="shared-guide",
                title="Dana's Original",
                description="Mine",
                owner_id=owner.id,
            ),
            content="---\nname: shared-guide\ndescription: Mine\n---\n# Mine\n",
            files={},
        )
        await session.commit()

    # v2 template whose resource key (`helper_slot`) differs from agent name (`dana-bot`).
    doc = """version: 2
resources:
  helper_slot:
    type: agent
    name: dana-bot
    instructions: Help out.
    provider: claude
    machine: dana-box
    directory: "{$agents_dir}/{helper_slot.name}"
    addressing: owner
    skills:
      - name: shared-guide
        title: Template Copy
        description: Theirs
        content: "# Theirs\\n"
"""
    # Unknown resolution key -> 422
    bad_key = await http.post(
        "/gateway/rooms/from-template-document",
        json={
            "template": doc,
            "template_name": "dana-pack",
            "inputs": {},
            "skill_resolutions": {"helper_slot:shared-guide": "use_existing"},
        },
        cookies=cookies_for(owner),
    )
    assert bad_key.status_code == 422, bad_key.text

    # Invalid resolution value -> 422
    bad_val = await http.post(
        "/gateway/rooms/from-template-document",
        json={
            "template": doc,
            "template_name": "dana-pack",
            "inputs": {},
            "skill_resolutions": {"dana-bot:shared-guide": "overwrite"},
        },
        cookies=cookies_for(owner),
    )
    assert bad_val.status_code == 422, bad_val.text

    # Planner slot identity (`dana-bot:shared-guide`) with `use_existing` -> reuses existing, no 2nd copy
    ok = await http.post(
        "/gateway/rooms/from-template-document",
        json={
            "template": doc,
            "template_name": "dana-pack",
            "inputs": {},
            "skill_resolutions": {"dana-bot:shared-guide": "use_existing"},
        },
        cookies=cookies_for(owner),
    )
    assert ok.status_code == 201, ok.text
    agent_id = ok.json()["created_agents"][0]["agent_id"]

    async with harness.session_factory() as session:
        all_owner_skills = await _SKILL_STORE.list_for_user(session, owner.id)
        attached = await _SKILL_STORE.list_agent_skills(session, agent_id)
    assert [s.id for s in all_owner_skills] == [existing.skill.id]
    assert [s.id for s in attached] == [existing.skill.id]


async def test_from_template_older_route_rejects_fake_official_trust_bypass_and_attaches(
    harness: Harness, http: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "bob")
    controller = await enroll_console(harness, http, owner, name="bob-box")
    await _online(http, controller)

    async with harness.session_factory() as session:
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="bob-lib",
                title="Bob Lib",
                description="Bob's skill",
                owner_id=owner.id,
            ),
            content="---\nname: bob-lib\ndescription: Bob's skill\n---\n# Bob\n",
            files={},
        )
        await session.commit()

    def _agent_body(name: str, skills: list[object]) -> dict[str, object]:
        return {
            "slot": name,
            "name": name,
            "description": "Helper",
            "display_name": name,
            "instructions": "Help out.",
            "provider": "claude",
            "machine": "bob-box",
            "model": None,
            "advanced_config": {},
            "isolation": "shared",
            "auto_mode": False,
            "auto_approve": False,
            "directory": f"/tmp/{name}",
            "addressing": "owner",
            "can_manage_agents": False,
            "connections": [],
            "skills": skills,
        }

    # 1. Fake official template_id with blocked inline content MUST still hit Trust -> 422
    trust = _BlockingTrust()
    set_skills_trust_client(trust)
    try:
        blocked = await http.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [
                    _agent_body(
                        "blocked-bot",
                        [
                            {
                                "name": "evil-inline",
                                "description": "Spoofed official",
                                "content": "BLOCK_ME secret",
                            }
                        ],
                    )
                ],
                "yaml": None,
                "template_name": "bug-triage-room",
                "template_id": "official:bug-triage-room",
            },
            cookies=cookies_for(owner),
        )
        assert blocked.status_code == 422, blocked.text
        assert trust.calls >= 1
        assert "Switch Trust stopped the skill evil-inline" in blocked.text

        # 2. Clean run on older route attaches both named & inline skills and does NOT stamp template_id
        ok = await http.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [
                    _agent_body(
                        "clean-old-bot",
                        [
                            "bob-lib",
                            {
                                "name": "old-route-inline",
                                "title": "Old Route Inline",
                                "description": "Clean inline",
                                "content": "# Clean\n",
                            },
                        ],
                    )
                ],
                "yaml": None,
                "template_name": "old-pack",
                "template_id": "official:bug-triage-room",
            },
            cookies=cookies_for(owner),
        )
        assert ok.status_code == 201, ok.text
        agent_id = ok.json()["created_agents"][0]["agent_id"]
    finally:
        set_skills_trust_client(NullTrustClient())

    async with harness.session_factory() as session:
        attached = {
            s.slug for s in await _SKILL_STORE.list_agent_skills(session, agent_id)
        }
        imported = await _SKILL_STORE.get_by_owner_slug(
            session, owner.id, "old-route-inline"
        )
    assert attached == {"bob-lib", "old-route-inline"}
    assert imported is not None
    assert imported.template_id is None


async def test_template_updates_run_commits_official_skill_updates_and_strips_inline_skills(
    harness: Harness,
    http: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await add_member(harness.session_factory, "cara")
    controller = await enroll_console(harness, http, owner, name="cara-box")
    await _online(http, controller)

    v1_doc = """version: 2
resources:
  helper:
    type: agent
    name: cara-bot
    instructions: Help v1.
    provider: claude
    machine: cara-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
    skills:
      - name: cara-guide
        title: Cara Guide v1
        description: v1
        content: "# v1\\n"
"""
    v2_doc = v1_doc.replace("v1", "v2")
    fake_v2 = OfficialTemplate(
        id="official:cara-pack",
        name="cara-pack",
        description="Test pack",
        kind="agent",
        content=v2_doc,
        use_case="engineering",
        run_blocked_reason=None,
        version=2,
    )

    # Create a real managed agent via /from-template-document (without skills so we seed v1 cleanly)
    base_doc = """version: 2
resources:
  helper:
    type: agent
    name: cara-bot
    instructions: Help v1.
    provider: claude
    machine: cara-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
"""
    res = await http.post(
        "/gateway/rooms/from-template-document",
        json={"template": base_doc, "template_name": "cara-pack", "inputs": {}},
        cookies=cookies_for(owner),
    )
    assert res.status_code == 201, res.text
    agent_id = res.json()["created_agents"][0]["agent_id"]

    # Seed v1 Library skill directly, attach it to the agent, and record a v1 TemplateInstall
    v1_plans = render_plans(v1_doc, {}, {})
    v1_fp = {
        k: fingerprint(v)
        for k, v in agent_fields(
            strip_inline_skills_from_plan(v1_plans["helper"])
        ).items()
    }
    canonical_v1 = render_skill_markdown("cara-guide", "v1", "# v1\n")
    bsha_v1 = compute_skill_bundle_sha256(canonical_v1, {})
    tsha_v1 = compute_template_skill_sha256("Cara Guide v1", canonical_v1, {})

    async with harness.session_factory() as session:
        created_bundle = await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=TENANT_ZERO_ID,
                slug="cara-guide",
                title="Cara Guide v1",
                description="v1",
                owner_id=owner.id,
                source_kind="template",
                imported_content_sha256=bsha_v1,
                template_id="official:cara-pack",
                template_skill_key="cara-guide",
                template_content_sha256=format_template_sha(1, tsha_v1),
            ),
            content=canonical_v1,
            files={},
        )
        await _SKILL_STORE.attach_to_agent(session, agent_id, created_bundle.skill.id)
        await TemplateInstallStore().create(
            session,
            owner_id=owner.id,
            source="official",
            template_id="official:cara-pack",
            template_name="cara-pack",
            revision=1,
            inputs={},
            builtins={},
            resources=[
                NewInstallResource(
                    key="helper",
                    agent_id=agent_id,
                    room_id=None,
                    fingerprints=v1_fp,
                )
            ],
        )
        await session.commit()

        before_def = (
            await session.execute(
                select(AgentDefinition).where(AgentDefinition.agent_id == agent_id)
            )
        ).scalar_one()
        before_rev = before_def.revision

    monkeypatch.setattr(
        template_updates_module,
        "official_templates",
        lambda: (fake_v2,),
    )
    monkeypatch.setattr(
        template_updates_module,
        "official_templates_with_inline_skills",
        lambda: (fake_v2,),
    )
    updates = TemplateUpdates(
        engine=harness.session_factory.kw["bind"],
        session_factory=harness.session_factory,
        management=harness.management.service,
        protocol=harness.protocol,
    )
    await updates.run([TENANT_ZERO_ID])

    async with harness.session_factory() as session:
        updated = await _SKILL_STORE.get_by_owner_slug(session, owner.id, "cara-guide")
        assert updated is not None
        assert updated.title == "Cara Guide v2"
        assert updated.template_content_sha256 is not None
        assert updated.template_content_sha256.startswith("v2:")

        after_def = (
            await session.execute(
                select(AgentDefinition).where(AgentDefinition.agent_id == agent_id)
            )
        ).scalar_one()
        assert after_def.revision > before_rev
        parsed_def = stored_definition(after_def.definition)
        assert not parsed_def.get("skills"), (
            f"update_install must never write inline skills onto AgentDefinition.skills: {parsed_def}"
        )


async def test_preview_route_official_required_inputs_200_and_duplicate_skill_422(
    harness: Harness, http: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "eve")

    # 1. Official template with required inputs and no skills -> 200 empty (not 422)
    off = next(t for t in official_templates() if "required: true" in t.content)
    res_off = await http.post(
        f"/gateway/templates/{off.id}/preview",
        json={"inputs": {}},
        cookies=cookies_for(owner),
    )
    assert res_off.status_code == 200, res_off.text
    assert res_off.json()["skill_plan"] == []
    assert res_off.json()["waiting_for_inputs"] is False

    # 2. Duplicate skill name on one agent -> 422 (not 500)
    dup_doc = """version: 2
resources:
  helper:
    type: agent
    name: dup-preview-bot
    instructions: hi
    skills:
      - name: same-s
        description: a
        content: "# a\\n"
      - name: same-s
        description: b
        content: "# b\\n"
"""
    res_dup = await http.post(
        f"/gateway/templates/{off.id}/preview",
        json={"template": dup_doc, "inputs": {}},
        cookies=cookies_for(owner),
    )
    assert res_dup.status_code == 422, res_dup.text


async def test_deferred_start_stops_until_attach_and_undoes_on_start_failure(
    harness: Harness,
    http: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await add_member(harness.session_factory, "frank")
    controller = await enroll_console(harness, http, owner, name="frank-box")
    await _online(http, controller)

    doc = """version: 2
resources:
  helper:
    type: agent
    name: deferred-bot
    instructions: Help.
    provider: claude
    machine: frank-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
    skills:
      - name: deferred-skill
        title: Deferred Skill
        description: Attached before start
        content: "# Deferred\\n"
"""
    port = gateway_rooms.management_port()
    assert port is not None
    orig_create = port.create_agent
    orig_update = port.update_managed_agent
    events: list[tuple[str, object]] = []

    async def spy_create(tenant_id, owner_id, spec, protocol):
        events.append(("create", spec.start))
        return await orig_create(tenant_id, owner_id, spec, protocol)

    async def spy_update(tenant_id, owner_id, agent_id, changes, protocol):
        async with harness.session_factory() as session:
            attached = [
                s.slug for s in await _SKILL_STORE.list_agent_skills(session, agent_id)
            ]
        events.append(("start", changes.desired_state, attached))
        return await orig_update(tenant_id, owner_id, agent_id, changes, protocol)

    monkeypatch.setattr(port, "create_agent", spy_create)
    monkeypatch.setattr(port, "update_managed_agent", spy_update)

    res = await http.post(
        "/gateway/rooms/from-template-document",
        json={"template": doc, "template_name": "deferred-pack", "inputs": {}},
        cookies=cookies_for(owner),
    )
    assert res.status_code == 201, res.text
    assert events == [
        ("create", False),
        ("start", "running", ["deferred-skill"]),
    ]

    # Now fail the start step with a ManagementError -> 409 run_undone ("starting agents failed")
    # leaving 0 agents and 0 newly created Library skills.
    fail_doc = """version: 2
resources:
  helper:
    type: agent
    name: fail-start-bot
    instructions: Help.
    provider: claude
    machine: frank-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
    skills:
      - name: fail-start-skill
        title: Fail Start Skill
        description: Should be undone
        content: "# Undo\\n"
"""

    async def failing_update(tenant_id, owner_id, agent_id, changes, protocol):
        raise ManagementError(503, "controller_offline", "machine went offline")

    monkeypatch.setattr(port, "update_managed_agent", failing_update)
    fail_res = await http.post(
        "/gateway/rooms/from-template-document",
        json={"template": fail_doc, "template_name": "fail-start-pack", "inputs": {}},
        cookies=cookies_for(owner),
    )
    assert fail_res.status_code == 409, fail_res.text
    assert fail_res.json()["code"] == "run_undone"
    assert "starting agents failed: machine went offline" in fail_res.json()["detail"]

    async with harness.session_factory() as session:
        leftover_agent = (
            await session.execute(select(Agent).where(Agent.name == "fail-start-bot"))
        ).scalar_one_or_none()
        leftover_skill = await _SKILL_STORE.get_by_owner_slug(
            session, owner.id, "fail-start-skill"
        )
    assert leftover_agent is None
    assert leftover_skill is None


async def test_anyio_cancel_scope_during_room_creation_undoes_agents_and_skills(
    harness: Harness,
    http: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await add_member(harness.session_factory, "grace")
    controller = await enroll_console(harness, http, owner, name="grace-box")
    await _online(http, controller)

    cancel_scope_holder: list[anyio.CancelScope] = []

    class _CancellingRooms(_NoRooms):
        async def read_template(self, text, *, inputs=None, builtins=None):
            return type(
                "Parsed",
                (),
                {
                    "spec": type("Spec", (), {"agents": [], "aliases": {}})(),
                    "kickoff": None,
                },
            )()

        async def check_entity_params(self, parsed, *, reader):
            return None

        async def check_bridges(self, parsed, *, creator):
            return None

        async def check_invites(self, parsed, *, user_id, agent_id):
            return None

        async def provision(self, *args, **kwargs):
            cancel_scope_holder[0].cancel()
            await anyio.sleep(0)
            raise AssertionError("should have been cancelled")

    harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = lambda: (
        _CancellingRooms()
    )

    doc = """version: 2
resources:
  helper:
    type: agent
    name: cancel-room-bot
    instructions: Help.
    provider: claude
    machine: grace-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
    skills:
      - name: cancel-room-skill
        title: Cancel Room Skill
        description: Must be undone on anyio cancel
        content: "# Cancel\\n"
  room:
    type: room
    name: cancel-room
    description: Cancel test
    bridge: "Switch Console"
    agents:
      - "{helper.name}"
"""
    with anyio.CancelScope() as scope:
        cancel_scope_holder.append(scope)
        await http.post(
            "/gateway/rooms/from-template-document",
            json={"template": doc, "template_name": "cancel-pack", "inputs": {}},
            cookies=cookies_for(owner),
        )
    assert scope.cancelled_caught

    async with harness.session_factory() as session:
        leftover_agent = (
            await session.execute(select(Agent).where(Agent.name == "cancel-room-bot"))
        ).scalar_one_or_none()
        leftover_skill = await _SKILL_STORE.get_by_owner_slug(
            session, owner.id, "cancel-room-skill"
        )
    assert leftover_agent is None
    assert leftover_skill is None

    # Also cancel during the listening wait inside TemplateAgents.create -> must undo agent + skill
    listen_scope_holder: list[anyio.CancelScope] = []

    async def cancelling_listening(self, tenant_id, created):
        listen_scope_holder[0].cancel()
        await anyio.sleep(0)
        raise AssertionError("should have been cancelled")

    monkeypatch.setattr(TemplateAgents, "_listening", cancelling_listening)
    listen_doc = """version: 2
resources:
  helper:
    type: agent
    name: cancel-listen-bot
    instructions: Help.
    provider: claude
    machine: grace-box
    directory: "{$agents_dir}/{helper.name}"
    addressing: owner
    skills:
      - name: cancel-listen-skill
        title: Cancel Listen Skill
        description: Must be undone on cancel during listening
        content: "# Cancel Listen\\n"
"""
    with anyio.CancelScope() as listen_scope:
        listen_scope_holder.append(listen_scope)
        await http.post(
            "/gateway/rooms/from-template-document",
            json={
                "template": listen_doc,
                "template_name": "cancel-listen-pack",
                "inputs": {},
            },
            cookies=cookies_for(owner),
        )
    assert listen_scope.cancelled_caught

    async with harness.session_factory() as session:
        listen_agent = (
            await session.execute(
                select(Agent).where(Agent.name == "cancel-listen-bot")
            )
        ).scalar_one_or_none()
        listen_skill = await _SKILL_STORE.get_by_owner_slug(
            session, owner.id, "cancel-listen-skill"
        )
    assert listen_agent is None
    assert listen_skill is None
