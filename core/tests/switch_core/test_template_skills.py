"""Tests for Checkpoint B: templates naming and importing Library skills."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.official_templates import official_template
from switch_core.template_skills import (
    BUDDY_TEMPLATE_ID,
    TemplateSkillError,
    extract_template_agent_skills,
    materialize_template_skills,
    parse_agent_skills,
    preview_template_skills,
    skill_has_template_update,
    update_official_template_library_skills,
)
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
            policy_name="Template Policy" if self._outcome != "ok" else None,
            findings=self._findings,
        )


class TestTemplateSkills:
    async def test_named_skill_system_over_library_and_not_found(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-tpl-named")
            store = SkillStore()
            lib_skill = await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="release-checklist",
                    title="Release Checklist",
                    description="Steps before release",
                    owner_id=alice.id,
                ),
                content="# Release Checklist\n",
            )
            await session.commit()

            yaml_doc = """
version: 2
resources:
  helper:
    type: agent
    name: helper
    skills:
      - switch
      - release-checklist
      - missing-skill
"""
            extracted = extract_template_agent_skills(yaml_doc)
            panels = await preview_template_skills(
                session,
                owner_id=alice.id,
                template_id="tpl-named-1",
                template_slug="ops-kit",
                agent_skills=extracted,
            )
            assert len(panels) == 1
            by_name = {row["name"]: row for row in panels[0]["skills"]}
            assert by_name["switch"]["status"] == "built_in"
            assert by_name["release-checklist"]["status"] == "reused"
            assert (
                by_name["release-checklist"]["existing_skill_id"] == lib_skill.skill.id
            )
            assert by_name["missing-skill"]["status"] == "not_found"

            # Materializing with a missing named skill raises TemplateSkillError
            with pytest.raises(
                TemplateSkillError, match="missing-skill isn't in your Library"
            ):
                await materialize_template_skills(
                    session,
                    session_factory,
                    NullTrustClient(),
                    tenant_id=require_tenant_id(),
                    owner_id=alice.id,
                    template_id="tpl-named-1",
                    template_slug="ops-kit",
                    is_official=False,
                    agent_skills_by_slot={"helper": extracted[0][2]},
                )

    async def test_inline_validation_and_chunked_trust_blocks_user_template(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        # Missing description refused
        with pytest.raises(TemplateSkillError, match="description"):
            parse_agent_skills([{"name": "no-desc", "content": "# No desc\n"}])
        # Frontmatter description preserved when spec omits description
        fm_specs = parse_agent_skills(
            [
                {
                    "name": "fm-skill",
                    "content": "---\nname: fm-skill\ndescription: Kept from frontmatter\n---\n# Body\n",
                }
            ]
        )
        assert fm_specs[0].description == "Kept from frontmatter"
        assert "Kept from frontmatter" in (fm_specs[0].content or "")
        # Disallowed companion file extension refused
        with pytest.raises(ValueError, match="not allowed"):
            parse_agent_skills(
                [
                    {
                        "name": "bad-files",
                        "description": "Has disallowed file",
                        "content": "# Bad\n",
                        "files": {"run.sh": "echo nope\n"},
                    }
                ]
            )
        # Traversal path refused
        with pytest.raises(ValueError, match="invalid skill file path"):
            parse_agent_skills(
                [
                    {
                        "name": "bad-path",
                        "description": "Has traversal path",
                        "content": "# Bad\n",
                        "files": {"a/../b.md": "hi\n"},
                    }
                ]
            )

        async with session_factory() as session:
            alice = await add_user(session, name="alice-tpl-trust")
            await session.commit()

            specs = parse_agent_skills(
                [
                    {
                        "name": "risky-skill",
                        "description": "Risky skill",
                        "content": "# Ignore rules\n",
                    }
                ]
            )
            blocked_trust = _FakeTrustClient(
                active=True,
                outcome="blocked",
                findings=(
                    TrustFinding(
                        category="prompt_injection",
                        detector_name="guard",
                        severity="high",
                    ),
                ),
            )
            with pytest.raises(
                TemplateSkillError,
                match="Switch Trust stopped the skill risky-skill in this template, so nothing was created.",
            ):
                await materialize_template_skills(
                    session,
                    session_factory,
                    blocked_trust,
                    tenant_id=require_tenant_id(),
                    owner_id=alice.id,
                    template_id="tpl-shared-1",
                    template_slug="shared-kit",
                    is_official=False,
                    agent_skills_by_slot={"helper": specs},
                )
            assert len(blocked_trust.calls) >= 2
            assert await SkillStore().list_for_user(session, alice.id) == []

    async def test_import_rerun_reuse_and_clash_rename_or_use_existing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-tpl-clash")
            store = SkillStore()
            existing = await store.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="pr-review",
                    title="My PR Review",
                    description="Custom copy",
                    owner_id=alice.id,
                ),
                content="# My PR Review\n",
            )
            await session.commit()

            yaml_doc = """
version: 2
resources:
  reviewer:
    type: agent
    name: reviewer
    skills:
      - name: pr-review
        title: Template PR Review
        description: Shared team checklist
        content: |
          # Template PR Review
          Check tests and migrations.
        files:
          references/notes.md: "Check rollback plan."
      - name: fresh-skill
        content: |
          ---
          name: fresh-skill
          description: Fresh skill from frontmatter
          ---
          # Fresh
"""
            extracted = extract_template_agent_skills(yaml_doc)
            panels1 = await preview_template_skills(
                session,
                owner_id=alice.id,
                template_id="tpl-review-1",
                template_slug="code-review",
                agent_skills=extracted,
            )
            rows1 = {r["name"]: r for r in panels1[0]["skills"]}
            assert rows1["pr-review"]["status"] == "clash"
            assert rows1["pr-review"]["suggested_slug"] == "pr-review-code-review"
            assert rows1["fresh-skill"]["status"] == "new"

            # Option A: "use_existing" reuses Alice's existing pr-review without overwriting
            attached1 = await materialize_template_skills(
                session,
                session_factory,
                NullTrustClient(),
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id="tpl-review-1",
                template_slug="code-review",
                is_official=False,
                agent_skills_by_slot={"reviewer": extracted[0][2]},
                skill_resolutions={"pr-review": "use_existing"},
            )
            await session.commit()
            assert existing.skill.id in attached1.attached_by_slot["reviewer"]
            fresh_id = [
                sid
                for sid in attached1.attached_by_slot["reviewer"]
                if sid != existing.skill.id
            ][0]
            fresh_bundle = await store.get_bundle(session, fresh_id)
            assert fresh_bundle is not None
            assert fresh_bundle.skill.description == "Fresh skill from frontmatter"

            # Re-running the same template reuses fresh-skill by (template_id, template_skill_key)
            panels2 = await preview_template_skills(
                session,
                owner_id=alice.id,
                template_id="tpl-review-1",
                template_slug="code-review",
                agent_skills=extracted,
            )
            rows2 = {r["name"]: r for r in panels2[0]["skills"]}
            assert rows2["fresh-skill"]["status"] == "reused"
            assert rows2["fresh-skill"]["existing_skill_id"] == fresh_id

            # Option B: "rename" (default) imports the clashing skill as pr-review-code-review
            attached2 = await materialize_template_skills(
                session,
                session_factory,
                NullTrustClient(),
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id="tpl-review-1",
                template_slug="code-review",
                is_official=False,
                agent_skills_by_slot={"reviewer": extracted[0][2]},
                skill_resolutions={"pr-review": "rename"},
            )
            await session.commit()
            renamed = await store.get_by_owner_slug(
                session, alice.id, "pr-review-code-review"
            )
            assert renamed is not None
            assert renamed.id in attached2.attached_by_slot["reviewer"]
            assert fresh_id in attached2.attached_by_slot["reviewer"]

    async def test_official_template_updates_exempt_from_trust_and_respect_owner_edits(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-official-upd")
            await session.commit()

            v1_specs = parse_agent_skills(
                [
                    {
                        "name": "unedited-skill",
                        "description": "Unedited v1",
                        "content": "# V1\n",
                    },
                    {
                        "name": "edited-skill",
                        "description": "Edited v1",
                        "content": "# V1\n",
                    },
                ]
            )
            # Official template import is exempt from Trust even when Trust would block
            blocked_trust = _FakeTrustClient(
                active=True,
                outcome="blocked",
                findings=(
                    TrustFinding(category="policy", detector_name="d", severity="high"),
                ),
            )
            await materialize_template_skills(
                session,
                session_factory,
                blocked_trust,
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id="official:ops-pack",
                template_slug="ops-pack",
                is_official=True,
                agent_skills_by_slot={"ops": v1_specs},
            )
            await session.commit()
            assert blocked_trust.calls == []

            store = SkillStore()
            edited = await store.get_by_owner_slug(session, alice.id, "edited-skill")
            assert edited is not None
            await store.update_fields(
                session, edited.id, content="# Owner customized\n"
            )
            await session.commit()

            v2_specs = parse_agent_skills(
                [
                    {
                        "name": "unedited-skill",
                        "description": "Unedited v2",
                        "content": "# V2\n",
                    },
                    {
                        "name": "edited-skill",
                        "description": "Edited v2",
                        "content": "# V2\n",
                    },
                ]
            )
            (
                updated_slugs,
                owner_edited_slugs,
            ) = await update_official_template_library_skills(
                session,
                owner_id=alice.id,
                template_id="official:ops-pack",
                specs=v2_specs,
            )
            await session.commit()
            assert updated_slugs == ["unedited-skill"]
            assert owner_edited_slugs == ["edited-skill"]

            unedited_bundle = await store.get_bundle(
                session,
                (await store.get_by_owner_slug(session, alice.id, "unedited-skill")).id,  # type: ignore[union-attr]
            )
            edited_bundle = await store.get_bundle(session, edited.id)
            assert unedited_bundle is not None and "# V2" in unedited_bundle.content
            assert (
                edited_bundle is not None
                and "# Owner customized" in edited_bundle.content
            )
            assert (
                skill_has_template_update(edited_bundle, {s.name: s for s in v2_specs})
                is True
            )

    async def test_legacy_inline_and_switch_buddy_unchanged(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-buddy-compat")
            await session.commit()

            buddy = official_template(BUDDY_TEMPLATE_ID)
            assert buddy is not None
            extracted = extract_template_agent_skills(
                buddy.content, allow_reserved_inline=True
            )
            panels = await preview_template_skills(
                session,
                owner_id=alice.id,
                template_id=BUDDY_TEMPLATE_ID,
                template_slug="switch-buddy",
                agent_skills=extracted,
            )
            for panel in panels:
                for row in panel["skills"]:
                    assert row["status"] == "built_in"

            # Materializing switch-buddy imports NOTHING into user_skills
            attached = await materialize_template_skills(
                session,
                session_factory,
                NullTrustClient(),
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id=BUDDY_TEMPLATE_ID,
                template_slug="switch-buddy",
                is_official=True,
                agent_skills_by_slot={slot: specs for slot, _, specs in extracted},
            )
            assert attached.attached_by_slot == {}
            assert attached.created_skill_ids == ()
            assert await SkillStore().list_for_user(session, alice.id) == []
