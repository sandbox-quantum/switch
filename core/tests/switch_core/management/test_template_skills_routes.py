"""Route-level tests for template skills through /from-template-document, /from-template, and TemplateUpdates.run."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import switch_core.management.template_updates as template_updates_module
from switch_core.db.models import TENANT_ZERO_ID, Skill, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.rooms import router as rooms_router
from switch_core.management.template_updates import TemplateUpdates
from switch_core.official_templates import OfficialTemplate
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
    from switch_core.gateway import rooms as gateway_rooms

    monkeypatch.setattr(gateway_rooms, "LISTEN_TIMEOUT_SECONDS", 0.1)
    h = build_harness(session_factory)
    h.gateway_app.include_router(rooms_router, prefix="/rooms")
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

        # 2. Clean run on older route attaches both named & inline skills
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
    assert attached == {"bob-lib", "old-route-inline"}


async def test_template_updates_run_commits_official_skill_updates(
    harness: Harness,
    http: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await add_member(harness.session_factory, "cara")
    v1_doc = """version: 2
resources:
  helper:
    type: agent
    name: cara-bot
    instructions: hi
    provider: claude
    machine: cara-box
    directory: /tmp/cara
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
        kind="room",
        content=v2_doc,
        use_case="engineering",
        run_blocked_reason=None,
        version=2,
    )

    from switch_core.agent_templates import plan_template
    from switch_core.template_skills import (
        import_and_attach_template_skills,
        validate_and_trust_template_skills,
    )

    controller = await enroll_console(harness, http, owner, name="cara-box")
    await _online(http, controller)
    # Seed v1 imported skill directly
    plan = plan_template(
        v1_doc,
        {},
        {},
        builtins={},
        machines=[
            {
                "id": controller.controller_id,
                "name": "cara-box",
                "online": True,
                "providers": [{"id": "claude", "ready": True}],
                "agents_dir": "/tmp/agents",
            }
        ],
        providers={"claude"},
    )
    prep = await validate_and_trust_template_skills(
        harness.session_factory,
        tenant_id=TENANT_ZERO_ID,
        owner_id=owner.id,
        template_id="official:cara-pack",
        template_slug="cara-pack",
        plans=plan.new_agents,
        trust_exempt_official=True,
    )
    await import_and_attach_template_skills(
        harness.session_factory,
        tenant_id=TENANT_ZERO_ID,
        owner_id=owner.id,
        prepared=replace(prep, template_revision=1),
        created_agents=[{"slot": plan.new_agents[0].slot, "agent_id": ""}],
    )
    # Attach via a fresh skill row created in run: verify TemplateUpdates.run itself commits v2
    async with harness.session_factory() as session:
        sk = await _SKILL_STORE.get_by_owner_slug(session, owner.id, "cara-guide")
        if sk is None:
            # created_agents had empty aid, so create the skill row with v1 sha
            from switch_core.skill_validation import (
                compute_skill_bundle_sha256,
                render_skill_markdown,
            )
            from switch_core.template_skills import (
                compute_template_skill_sha256,
                format_template_sha,
            )

            canonical = render_skill_markdown("cara-guide", "v1", "# v1\n")
            bsha = compute_skill_bundle_sha256(canonical, {})
            tsha = compute_template_skill_sha256("Cara Guide v1", canonical, {})
            await _SKILL_STORE.create_with_files(
                session,
                Skill(
                    tenant_id=TENANT_ZERO_ID,
                    slug="cara-guide",
                    title="Cara Guide v1",
                    description="v1",
                    owner_id=owner.id,
                    source_kind="template",
                    imported_content_sha256=bsha,
                    template_id="official:cara-pack",
                    template_skill_key="cara-guide",
                    template_content_sha256=format_template_sha(1, tsha),
                ),
                content=canonical,
                files={},
            )
            await session.commit()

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
