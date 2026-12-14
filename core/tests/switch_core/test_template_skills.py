"""Tests for PR 2 Checkpoint B: template skills (named + inline, preview, Trust, reuse, clashes, official updates, legacy/Buddy compat)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.official_templates import official_template
from switch_core.template_skills import (
    TemplateSkillMissingError,
    TemplateSkillTrustBlockedError,
    build_template_skill_plan,
    extract_agent_skills_from_yaml,
    prepare_and_import_template_skills,
    update_official_template_imported_skills,
)
from switch_core.trust.client import NullTrustClient, TrustCheckResult, TrustFinding
from switch_core.trust.skills import set_skills_trust_client
from tests.switch_core.gateway.agent_route_harness import add_user

_SKILL_STORE = SkillStore()


class _SecretBlockingTrust:
    async def is_active(self, tenant_id: str) -> bool:
        return True

    async def check(
        self, *, tenant_id: str, role: str, room_id: str, content: str
    ) -> TrustCheckResult:
        if "BLOCK_ME" in content:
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


async def test_template_skill_plan_import_reuse_clashes_and_named_lookup(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-tpl")
        # Owner already has a Library skill named `release-notes` and `existing-ref`
        s1 = Skill(
            tenant_id=require_tenant_id(),
            slug="release-notes",
            title="My Release Notes",
            description="Mine",
            owner_id=alice.id,
        )
        await _SKILL_STORE.create_with_files(
            session,
            s1,
            content="---\nname: release-notes\n---\n# My Release Notes\n",
            files={},
        )
        s2 = Skill(
            tenant_id=require_tenant_id(),
            slug="existing-ref",
            title="Existing Ref",
            description="Existing",
            owner_id=alice.id,
        )
        await _SKILL_STORE.create_with_files(
            session,
            s2,
            content="---\nname: existing-ref\n---\n# Existing Ref\n",
            files={},
        )
        await session.commit()
        existing_release_id = s1.id
        existing_ref_id = s2.id

    doc = """
version: 2
name: Release Crew
agents:
  lead:
    name: release-lead
    skills:
      - switch-buddy
      - existing-ref
      - missing-skill
      - name: release-notes
        title: Template Release Notes
        description: From template.
        content: |
          # Template Release Notes
        files:
          refs/check.md: "- Check CI"
      - name: brand-new
        content: |
          # Brand New Skill
"""
    agent_skills = extract_agent_skills_from_yaml(doc)
    assert len(agent_skills) == 1

    # 1. Preview shows built_in (system-first), reused (named Library), not_found, clash, and new
    async with session_factory() as session:
        plans = await build_template_skill_plan(
            session,
            owner_id=alice.id,
            template_id="tpl-1",
            template_slug="release-crew",
            agent_skills=agent_skills,
        )
    assert len(plans) == 1
    by_slug = {row.slug: row for row in plans[0].skills}
    assert by_slug["switch-buddy"].status == "built_in"
    assert by_slug["existing-ref"].status == "reused"
    assert by_slug["missing-skill"].status == "not_found"
    assert by_slug["release-notes"].status == "clash"
    assert by_slug["release-notes"].suggested_slug == "release-notes-release-crew"
    assert by_slug["brand-new"].status == "new"

    # 2. Missing named skill refuses run cleanly before writing anything
    with pytest.raises(TemplateSkillMissingError, match="missing-skill"):
        await prepare_and_import_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id="tpl-1",
            template_slug="release-crew",
            agent_skills=agent_skills,
        )

    # 3. Remove missing-skill and run with default suffix resolution
    valid_doc = doc.replace("      - missing-skill\n", "")
    valid_agent_skills = extract_agent_skills_from_yaml(valid_doc)
    sys_map, lib_map = await prepare_and_import_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=alice.id,
        template_id="tpl-1",
        template_slug="release-crew",
        agent_skills=valid_agent_skills,
    )
    assert [s["name"] for s in sys_map["lead"]] == ["switch-buddy"]
    assert len(lib_map["lead"]) == 3
    assert existing_ref_id in lib_map["lead"]
    assert existing_release_id not in lib_map["lead"]  # suffixed copy created instead

    # 4. Re-running the same template reuses imported skills by (template_id, template_skill_key)
    async with session_factory() as session:
        plans2 = await build_template_skill_plan(
            session,
            owner_id=alice.id,
            template_id="tpl-1",
            template_slug="release-crew",
            agent_skills=valid_agent_skills,
        )
    statuses2 = {row.slug: row.status for row in plans2[0].skills}
    assert statuses2["release-notes-release-crew"] == "reused"
    assert statuses2["brand-new"] == "reused"

    # 5. Another template with clash + `use_existing` attaches owner's existing skill instead
    _, lib_map_existing = await prepare_and_import_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=alice.id,
        template_id="tpl-2",
        template_slug="other-crew",
        agent_skills=valid_agent_skills,
        skill_resolutions={"lead:release-notes": "use_existing"},
    )
    assert existing_release_id in lib_map_existing["lead"]


async def test_user_template_inline_skill_runs_trust_and_official_update_exempt(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-trust-tpl")
        await session.commit()

    bad_doc = """
version: 2
name: Risky
agents:
  helper:
    name: helper
    skills:
      - name: risky-skill
        content: "# Risky\\nBLOCK_ME\\n"
"""
    set_skills_trust_client(_SecretBlockingTrust())  # type: ignore[arg-type]
    try:
        # User/shared template inline skill is refused by Trust before writing anything
        with pytest.raises(
            TemplateSkillTrustBlockedError,
            match="Switch Trust stopped the skill risky-skill in this template",
        ):
            await prepare_and_import_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id="user-tpl-1",
                template_slug="risky",
                agent_skills=extract_agent_skills_from_yaml(bad_doc),
            )

        # Official template import + revision update is exempt from Trust
        off_v1 = """
version: 2
name: Official Kit
agents:
  helper:
    name: helper
    skills:
      - name: kit-unedited
        content: "# v1\\nBLOCK_ME\\n"
      - name: kit-edited
        content: "# v1\\n"
"""
        _, lib_map = await prepare_and_import_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id="official:test-kit",
            template_slug="test-kit",
            agent_skills=extract_agent_skills_from_yaml(off_v1),
        )
        assert len(lib_map["helper"]) == 2

        # Owner edits `kit-edited`
        async with session_factory() as session:
            edited_row = await _SKILL_STORE.get_by_owner_slug(
                session, alice.id, "kit-edited"
            )
            assert edited_row is not None
            await _SKILL_STORE.update_fields(
                session,
                edited_row.id,
                content="---\nname: kit-edited\n---\n# Owner custom\n",
            )
            await session.commit()

        # Official revision v2 updates `kit-unedited` in place, flags `kit-edited` with template_update_available
        off_v2 = """
version: 2
name: Official Kit
agents:
  helper:
    name: helper
    skills:
      - name: kit-unedited
        content: "# v2 updated\\nBLOCK_ME\\n"
      - name: kit-edited
        content: "# v2 ignored for owner\\n"
"""
        async with session_factory() as session:
            await update_official_template_imported_skills(
                session, template_id="official:test-kit", document=off_v2
            )
            await session.commit()

            u_bundle = await _SKILL_STORE.get_bundle(
                session,
                (
                    await _SKILL_STORE.get_by_owner_slug(
                        session, alice.id, "kit-unedited"
                    )
                ).id,  # type: ignore[union-attr]
            )
            e_bundle = await _SKILL_STORE.get_bundle(
                session,
                (
                    await _SKILL_STORE.get_by_owner_slug(
                        session, alice.id, "kit-edited"
                    )
                ).id,  # type: ignore[union-attr]
            )
            assert u_bundle is not None and "# v2 updated" in u_bundle.content
            assert u_bundle.skill.template_update_available is False
            assert e_bundle is not None and "# Owner custom" in e_bundle.content
            assert e_bundle.skill.template_update_available is True
    finally:
        set_skills_trust_client(NullTrustClient())


async def test_legacy_inline_and_switch_buddy_remain_compatible(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # 1. Legacy inline `{name, content}` parses cleanly in agent_templates
    # 1. Legacy v1 template with dict agents: and v2 template with resources: both parse
    v2_doc = """
version: 2
resources:
  helper:
    type: agent
    name: v2-helper
    provider: claude
    skills:
      - release-checklist
      - name: v2-inline
        content: "# V2\\n"
"""
    v2_specs = extract_agent_skills_from_yaml(v2_doc)
    assert len(v2_specs) == 1
    assert v2_specs[0][0] == "helper"
    assert [s.name for s in v2_specs[0][2]] == ["release-checklist", "v2-inline"]

    legacy_doc = """
agents:
  helper:
    name: legacy-helper
    machine: m1
    provider: claude
    skills:
      - name: legacy-guide
        content: "# Legacy\\n"
"""
    specs = extract_agent_skills_from_yaml(legacy_doc)
    assert len(specs) == 1 and specs[0][2][0].kind == "inline"

    # 2. switch-buddy official template stays system skills (skill_plan is empty)
    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    async with session_factory() as session:
        alice = await add_user(session, name="alice-buddy")
        await session.commit()
        plans = await build_template_skill_plan(
            session,
            owner_id=alice.id,
            template_id=buddy.id,
            template_slug=buddy.name,
            agent_skills=extract_agent_skills_from_yaml(buddy.content),
        )
        assert plans == []
