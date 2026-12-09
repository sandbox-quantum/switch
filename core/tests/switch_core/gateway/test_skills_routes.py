"""Tests for MVP Library skills storage and gateway routes (CHOO-4950 item 2)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
    delete_skill,
    detach_skill_from_agent,
    get_skill,
    list_agent_skills,
    list_skills,
    update_skill,
)
from switch_core.management.schemas import (
    MAX_SKILL_EXTRA_FILES,
    MAX_SKILL_TOTAL_BYTES,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()
_AGENT_STORE = AgentStore()
_USER_STORE = UserStore()


class TestSkillValidation:
    def test_rejects_reserved_and_invalid_slugs(self) -> None:
        for bad in ["switch", "Bad_Slug", "../evil", "-leading", "has space"]:
            with pytest.raises(ValidationError):
                SkillCreateRequest(slug=bad, content="# hi")

    def test_rejects_bad_and_normalized_collision_extra_file_paths(self) -> None:
        for bad_path in ["./SKILL.md", "SKILL.md", "../escape.md", "/etc/passwd", "a\\b.md", "."]:
            with pytest.raises(ValidationError):
                SkillCreateRequest(
                    slug="release-checklist",
                    content="# Steps",
                    files={bad_path: "x"},
                )

    def test_normalizes_and_enforces_extra_file_caps(self) -> None:
        ok = SkillCreateRequest(
            slug="release-checklist",
            content="# Steps",
            files={"templates/./note.md": "hello"},
        )
        assert ok.files == {"templates/note.md": "hello"}

        too_many = {f"f{i}.md": "x" for i in range(MAX_SKILL_EXTRA_FILES + 1)}
        with pytest.raises(ValidationError):
            SkillCreateRequest(slug="too-many", content="# hi", files=too_many)

        with pytest.raises(ValidationError):
            SkillCreateRequest(
                slug="too-big",
                content="# hi",
                files={
                    "a.txt": "x" * (MAX_SKILL_TOTAL_BYTES // 2),
                    "b.txt": "x" * (MAX_SKILL_TOTAL_BYTES // 2 + 100),
                },
            )


class TestSkillsCRUDAndAttachments:
    async def test_crud_multi_file_and_owner_isolation(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice")
            bob = await add_user(session, name="bob")

            created = await create_skill(
                SkillCreateRequest(
                    slug="release-checklist",
                    title="Release Checklist",
                    description="Steps before cutting a release.",
                    content="---\nname: release-checklist\n---\n# Steps\n",
                    files={"templates/notes.md": "Template body"},
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            assert created.slug == "release-checklist"
            assert created.title == "Release Checklist"
            assert created.file_count == 2
            assert created.files == {"templates/notes.md": "Template body"}

            # Duplicate slug for same owner is 409; different owner is allowed.
            with pytest.raises(HTTPException) as dup_exc:
                await create_skill(
                    SkillCreateRequest(slug="release-checklist", content="# dup"),
                    alice,
                    session,
                    _SKILL_STORE,
                )
            assert dup_exc.value.status_code == 409

            bob_skill = await create_skill(
                SkillCreateRequest(slug="release-checklist", content="# Bob's copy"),
                bob,
                session,
                _SKILL_STORE,
            )
            assert bob_skill.id != created.id

            # Alice sees only her skill; Bob cannot read/edit/delete Alice's skill.
            alice_list = await list_skills(alice, session, _SKILL_STORE)
            assert [s.id for s in alice_list] == [created.id]
            assert alice_list[0].file_count == 2

            with pytest.raises(HTTPException) as exc:
                await get_skill(created.id, bob, session, _SKILL_STORE, _USER_STORE)
            assert exc.value.status_code == 404

            with pytest.raises(HTTPException) as exc:
                await update_skill(
                    created.id,
                    SkillUpdateRequest(title="Hacked"),
                    bob,
                    session,
                    _SKILL_STORE,
                )
            assert exc.value.status_code == 404

            # Alice updates her skill.
            updated = await update_skill(
                created.id,
                SkillUpdateRequest(
                    title="Release Checklist v2",
                    content="# Updated steps",
                    files={"templates/notes.md": "v2", "examples/pr.md": "ex"},
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            assert updated.title == "Release Checklist v2"
            assert updated.file_count == 3

            # Delete removes it cleanly.
            resp = await delete_skill(created.id, alice, session, _SKILL_STORE)
            assert resp.status_code == 204
            assert await list_skills(alice, session, _SKILL_STORE) == []

    async def test_attach_detach_permissions_and_cascades(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice2")
            bob = await add_user(session, name="bob2")
            agent = await add_agent(session, name="alice-bot", owner_id=alice.id)
            skill = await create_skill(
                SkillCreateRequest(slug="triage", content="# Triage steps"),
                alice,
                session,
                _SKILL_STORE,
            )

            # Bob cannot list/attach/detach skills on Alice's agent.
            with pytest.raises(HTTPException) as exc:
                await attach_skill_to_agent(
                    agent.id, skill.id, bob, session, _AGENT_STORE, _SKILL_STORE
                )
            assert exc.value.status_code == 403

            # Alice attaches (idempotently) and sees it on both skill and agent.
            attached = await attach_skill_to_agent(
                agent.id, skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            assert attached.attached_agents_count == 1
            await attach_skill_to_agent(
                agent.id, skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )

            agent_skills = await list_agent_skills(
                agent.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            assert [s.id for s in agent_skills] == [skill.id]

            detail = await get_skill(
                skill.id, alice, session, _SKILL_STORE, _USER_STORE
            )
            assert [a.id for a in detail.attached_agents] == [agent.id]

            # Detach removes it from the agent but keeps the skill in Library.
            resp = await detach_skill_from_agent(
                agent.id, skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            assert resp.status_code == 204
            assert (
                await list_agent_skills(
                    agent.id, alice, session, _AGENT_STORE, _SKILL_STORE
                )
                == []
            )
            assert len(await list_skills(alice, session, _SKILL_STORE)) == 1

            # Re-attach then delete the agent: the skill survives in Library.
            await attach_skill_to_agent(
                agent.id, skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            await _AGENT_STORE.delete(session, agent.id)
            await session.commit()
            surviving = await get_skill(
                skill.id, alice, session, _SKILL_STORE, _USER_STORE
            )
            assert surviving.attached_agents == []

    async def test_attached_skills_merge_into_assignment_and_respect_combined_cap(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.models import AgentDefinition, require_tenant_id
        from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
        from switch_core.management.schemas import assignment_entry
        from switch_core.skill_validation import MAX_SKILLS, render_skill_markdown

        def_store = AgentDefinitionStore()
        async with session_factory() as session:
            alice = await add_user(session, name="alice3")
            agent = await add_agent(session, name="buddy-like", owner_id=alice.id)
            system_skills = [
                {"name": f"sys-{i}", "content": f"# Sys {i}"} for i in range(MAX_SKILLS - 1)
            ]
            row = AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=agent.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={
                    "provider": "claude",
                    "instructions": "Be helpful.",
                    "skills": system_skills,
                },
            )
            session.add(row)
            await session.flush()

            s1 = await create_skill(
                SkillCreateRequest(
                    slug="release-notes",
                    description="Draft release notes.",
                    content="# Plain markdown without frontmatter\n",
                    files={"templates/slack.md": "Slack template"},
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            s2 = await create_skill(
                SkillCreateRequest(slug="one-too-many", content="# Extra"),
                alice,
                session,
                _SKILL_STORE,
            )

            # Attaching a skill whose slug clashes with a built-in skill is refused (409).
            clash_skill = await create_skill(
                SkillCreateRequest(slug="sys-0", content="# Clash"),
                alice,
                session,
                _SKILL_STORE,
            )
            with pytest.raises(HTTPException) as clash_exc:
                await attach_skill_to_agent(
                    agent.id, clash_skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
                )
            assert clash_exc.value.status_code == 409

            # First Library skill fits (MAX_SKILLS - 1 + 1 == MAX_SKILLS).
            await attach_skill_to_agent(
                agent.id, s1.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            # Renaming an attached skill to clash with a built-in skill is also 409.
            with pytest.raises(HTTPException) as rename_clash:
                await update_skill(
                    s1.id,
                    SkillUpdateRequest(slug="sys-0"),
                    alice,
                    session,
                    _SKILL_STORE,
                )
            assert rename_clash.value.status_code == 409
            # Second exceeds combined cap (system + Library > MAX_SKILLS).
            with pytest.raises(HTTPException) as exc:
                await attach_skill_to_agent(
                    agent.id, s2.id, alice, session, _AGENT_STORE, _SKILL_STORE
                )
            assert exc.value.status_code == 422

            # Assignment entry merges system + rendered Library skill with frontmatter & files.
            attached = await _SKILL_STORE.list_for_agents(session, [agent.id])
            wire_attached = [
                {
                    "name": s.slug,
                    "content": render_skill_markdown(s.slug, s.description, s.content),
                    **({"files": dict(s.files)} if s.files else {}),
                }
                for s in attached[agent.id]
            ]
            entry = assignment_entry(
                row, agent, workspace_archived=False, attached_skills=wire_attached
            )
            delivered = entry["definition"]["skills"]
            assert len(delivered) == MAX_SKILLS
            lib_entry = next(s for s in delivered if s["name"] == "release-notes")
            assert "name: release-notes" in lib_entry["content"]
            assert "description: Draft release notes." in lib_entry["content"]
            assert "# Plain markdown without frontmatter" in lib_entry["content"]
            assert lib_entry["files"] == {"templates/slack.md": "Slack template"}

            # Bumping definition revisions increments revision cleanly.
            bumped = await def_store.bump_revisions(
                session, require_tenant_id(), [agent.id]
            )
            assert len(bumped) == 1
            assert bumped[0].revision == 2
