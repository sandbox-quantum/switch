"""Tests for MVP Library skills storage and gateway routes (CHOO-4950 item 2)."""

from __future__ import annotations

from typing import Any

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
        for bad_path in [
            "./SKILL.md",
            "SKILL.md",
            "../escape.md",
            "/etc/passwd",
            "a\\b.md",
            ".",
        ]:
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
                {"name": f"sys-{i}", "content": f"# Sys {i}"}
                for i in range(MAX_SKILLS - 1)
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
            attached = await _SKILL_STORE.list_bundles_for_agents(session, [agent.id])
            wire_attached = [
                {
                    "name": b.skill.slug,
                    "content": render_skill_markdown(
                        b.skill.slug, b.skill.description, b.content
                    ),
                    **({"files": dict(b.files)} if b.files else {}),
                }
                for b in attached[agent.id]
            ]
            entry = assignment_entry(
                row,
                agent,
                workspace_archived=False,
                attached_skills=wire_attached,
                room_settings={},
            )
            delivered = entry["definition"]["skills"]
            assert len(delivered) == MAX_SKILLS
            lib_entry = next(s for s in delivered if s["name"] == "release-notes")
            assert "name: release-notes" in lib_entry["content"]
            assert "description: Draft release notes." in lib_entry["content"]
            assert "# Plain markdown without frontmatter" in lib_entry["content"]
            assert lib_entry["files"] == {"templates/slack.md": "Slack template"}

            # Bumping definition revisions increments revision cleanly.
            before_rev = row.revision
            bumped = await def_store.bump_revisions(
                session, require_tenant_id(), [agent.id]
            )
            assert len(bumped) == 1
            assert bumped[0].revision == before_rev + 1

    async def test_frontmatter_hybrid_preserves_comments_and_extra_keys_and_enforces_limits(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from pydantic import ValidationError
        from sqlalchemy import func, select

        from switch_core.db.models import SkillBlob
        from switch_core.skill_validation import MAX_SKILL_DESCRIPTION_CHARS

        # Description > 1024 chars is rejected.
        with pytest.raises(ValidationError):
            SkillCreateRequest(
                slug="too-long",
                description="x" * (MAX_SKILL_DESCRIPTION_CHARS + 1),
                content="# Body",
            )

        pasted = (
            "---\n"
            "# Keep this comment\n"
            "name: pasted-skill\n"
            "allowed-tools: Read, Grep\n"
            "description: Imported from another repo.\n"
            "---\n\n"
            "# Steps\n1. Do the thing.\n"
        )
        async with session_factory() as session:
            alice = await add_user(session, name="alice4")
            # Create with slug omitted: parsed from SKILL.md frontmatter.
            created = await create_skill(
                SkillCreateRequest(content=pasted),
                alice,
                session,
                _SKILL_STORE,
            )
            assert created.slug == "pasted-skill"
            assert created.title == "pasted-skill"
            assert created.description == "Imported from another repo."
            assert "# Keep this comment" in created.content
            assert "allowed-tools: Read, Grep" in created.content

            # Updating description edits in-place, preserving comment and key order.
            updated = await update_skill(
                created.id,
                SkillUpdateRequest(description="Updated summary."),
                alice,
                session,
                _SKILL_STORE,
            )
            assert updated.description == "Updated summary."
            assert "# Keep this comment" in updated.content
            assert "allowed-tools: Read, Grep" in updated.content
            assert updated.content.index("name: pasted-skill") < updated.content.index(
                "allowed-tools: Read, Grep"
            )
            assert updated.content.index(
                "allowed-tools: Read, Grep"
            ) < updated.content.index("description: Updated summary.")

            # Deleting the skill prunes its unreferenced blob row.
            before_blobs = (
                await session.execute(select(func.count()).select_from(SkillBlob))
            ).scalar_one()
            assert before_blobs >= 1
            await delete_skill(created.id, alice, session, _SKILL_STORE)
            after_blobs = (
                await session.execute(select(func.count()).select_from(SkillBlob))
            ).scalar_one()
            assert after_blobs == before_blobs - 1

    async def test_e2e_lifecycle_create_attach_deliver_edit_detach(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.models import AgentDefinition, require_tenant_id
        from switch_core.management.schemas import assignment_entry
        from switch_core.skill_validation import render_skill_markdown

        async with session_factory() as session:
            alice = await add_user(session, name="alice5")
            agent = await add_agent(session, name="lifecycle-bot", owner_id=alice.id)
            row = AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=agent.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Helpful."},
            )
            session.add(row)
            await session.flush()

            async def delivered_skills() -> list[dict[str, object]]:
                attached = await _SKILL_STORE.list_bundles_for_agents(
                    session, [agent.id]
                )
                wire = [
                    {
                        "name": b.skill.slug,
                        "content": render_skill_markdown(
                            b.skill.slug, b.skill.description, b.content
                        ),
                        **({"files": dict(b.files)} if b.files else {}),
                    }
                    for b in attached.get(agent.id, ())
                ]
                return assignment_entry(
                    row,
                    agent,
                    workspace_archived=False,
                    attached_skills=wire,
                    room_settings={},
                )["definition"].get("skills", [])

            # 1. Create
            created = await create_skill(
                SkillCreateRequest(
                    slug="canary",
                    description="Canary v1.",
                    content="# Canary v1\nReturn ALPHA.\n",
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            assert await delivered_skills() == []

            # 2. Attach -> delivered
            await attach_skill_to_agent(
                agent.id, created.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            v1 = await delivered_skills()
            assert len(v1) == 1
            assert v1[0]["name"] == "canary"
            assert "ALPHA" in str(v1[0]["content"])

            # 3. Edit -> updated delivery
            await update_skill(
                created.id,
                SkillUpdateRequest(
                    description="Canary v2.",
                    content="# Canary v2\nReturn BRAVO.\n",
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            v2 = await delivered_skills()
            assert len(v2) == 1
            assert "BRAVO" in str(v2[0]["content"])
            assert "description: Canary v2." in str(v2[0]["content"])

            # 4. Detach -> removed from delivery
            await detach_skill_from_agent(
                agent.id, created.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            assert await delivered_skills() == []

    async def test_read_skill_operation_serves_builtin_and_library_skills_and_companion_files(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from types import SimpleNamespace

        from switch_core.bridges.agent.operations.callctx import (
            CallContext,
            call_context,
        )
        from switch_core.bridges.agent.operations.context import (
            init_operations_protocol,
        )
        from switch_core.bridges.agent.operations.skills import read_skill
        from switch_core.db.models import AgentDefinition, require_tenant_id

        async with session_factory() as session:
            alice = await add_user(session, name="alice6")
            agent = await add_agent(session, name="reader-bot", owner_id=alice.id)
            row = AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=agent.id,
                owner_id=alice.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={
                    "provider": "cursor",
                    "instructions": "Helpful.",
                    "skills": [
                        {
                            "name": "builtin-guide",
                            "content": "---\nname: builtin-guide\ndescription: Built-in\n---\n# Built-in\n",
                            "files": {"refs/extra.md": "Extra built-in note"},
                        }
                    ],
                },
            )
            session.add(row)
            await session.flush()

            created = await create_skill(
                SkillCreateRequest(
                    slug="release-checklist",
                    description="Release steps.",
                    content="# Release\nCheck CI.\n",
                    files={"templates/announce.md": "We shipped!"},
                ),
                alice,
                session,
                _SKILL_STORE,
            )
            await attach_skill_to_agent(
                agent.id, created.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            await session.commit()

            init_operations_protocol(
                SimpleNamespace(session_factory=session_factory)  # type: ignore[arg-type]
            )
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                # Built-in skill + companion file
                b_main = await read_skill("builtin-guide")
                assert b_main["path"] == "SKILL.md"
                assert "# Built-in" in b_main["content"]
                assert b_main["files"] == ["refs/extra.md"]
                b_extra = await read_skill("builtin-guide", "refs/extra.md")
                assert b_extra["content"] == "Extra built-in note"

                # Library skill + companion file
                l_main = await read_skill("release-checklist")
                assert l_main["path"] == "SKILL.md"
                assert "description: Release steps." in l_main["content"]
                assert l_main["files"] == ["templates/announce.md"]
                l_extra = await read_skill("release-checklist", "templates/announce.md")
                assert l_extra["content"] == "We shipped!"

                # Path traversal and unknown skills are refused.
                with pytest.raises(ValueError, match="invalid skill file path"):
                    await read_skill("release-checklist", "../secret.txt")
                with pytest.raises(ValueError, match="not attached"):
                    await read_skill("nonexistent-skill")

    async def test_binary_file_rejected_and_concurrent_blob_delete_preserved(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        import asyncio

        from pydantic import ValidationError

        from switch_core.db.models import Skill, require_tenant_id

        # Non-text (NUL byte) skill content and extra files are rejected on save.
        with pytest.raises(ValidationError, match="binary"):
            SkillCreateRequest(slug="bin-test", content="hello\x00world")
        with pytest.raises(ValidationError, match="binary"):
            SkillCreateRequest(
                slug="bin-extra",
                content="# OK",
                files={"assets/logo.png": "\x89PNG\x00data"},
            )

        # Two-session race: Session A deletes skill 1 while Session B concurrently
        # creates skill 2 referencing the exact same content hash. The FK
        # (`fk_skill_files_blob` ON DELETE RESTRICT) + savepoint guard prevents
        # Session A from deleting the shared blob out from under Session B.
        shared_body = "---\nname: shared-a\ndescription: Shared.\n---\n# Body\n"
        shared_extra = {"templates/common.md": "Identical companion content"}
        async with session_factory() as setup_session:
            alice = await add_user(setup_session, name="alice7")
            skill_a = await create_skill(
                SkillCreateRequest(
                    slug="shared-a",
                    description="Shared.",
                    content=shared_body,
                    files=shared_extra,
                ),
                alice,
                setup_session,
                _SKILL_STORE,
            )
            await setup_session.commit()

        b_flushed = asyncio.Event()
        skill_b_id: str | None = None

        async def session_b_create() -> None:
            nonlocal skill_b_id
            async with session_factory() as s_b:
                skill_b = Skill(
                    tenant_id=require_tenant_id(),
                    slug="shared-b",
                    title="shared-b",
                    description="Shared.",
                    owner_id=alice.id,
                )
                created_b = await _SKILL_STORE.create_with_files(
                    s_b, skill_b, content=shared_body, files=shared_extra
                )
                skill_b_id = created_b.skill.id
                b_flushed.set()
                await asyncio.sleep(0.05)
                await s_b.commit()

        async def session_a_delete() -> None:
            await b_flushed.wait()
            async with session_factory() as s_a:
                await _SKILL_STORE.delete(s_a, skill_a.id)
                await s_a.commit()

        await asyncio.gather(session_b_create(), session_a_delete())

        assert skill_b_id is not None
        async with session_factory() as verify_session:
            bundle_b = await _SKILL_STORE.get_bundle(verify_session, skill_b_id)
            assert bundle_b is not None
            assert bundle_b.files == shared_extra
            assert "# Body" in bundle_b.content

    async def test_corrupt_skill_blob_is_skipped_without_stalling_other_agents(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from sqlalchemy import select, update

        from switch_core.db.models import SkillBlob, SkillFile

        async with session_factory() as session:
            alice = await add_user(session, name="alice8")
            agent_bad = await add_agent(session, name="bad-agent", owner_id=alice.id)
            agent_good = await add_agent(session, name="good-agent", owner_id=alice.id)
            bad_skill = await create_skill(
                SkillCreateRequest(slug="bad-skill", content="# Bad"),
                alice,
                session,
                _SKILL_STORE,
            )
            good_skill = await create_skill(
                SkillCreateRequest(slug="good-skill", content="# Good"),
                alice,
                session,
                _SKILL_STORE,
            )
            await attach_skill_to_agent(
                agent_bad.id, bad_skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            await attach_skill_to_agent(
                agent_good.id, good_skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            # Corrupt bad_skill's blob directly in Postgres with invalid UTF-8 bytes.
            sha = (
                await session.execute(
                    select(SkillFile.content_sha256).where(
                        SkillFile.skill_id == bad_skill.id
                    )
                )
            ).scalar_one()
            await session.execute(
                update(SkillBlob)
                .where(SkillBlob.content_sha256 == sha)
                .values(data=b"\xff\xfe\x00invalid")
            )
            await session.flush()

            loaded = await _SKILL_STORE.list_bundles_for_agents(
                session, [agent_bad.id, agent_good.id]
            )
            assert agent_bad.id not in loaded
            assert [b.skill.slug for b in loaded[agent_good.id]] == ["good-skill"]

    async def test_template_skills_omit_null_files_in_storage_and_assignment(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.models import AgentDefinition, require_tenant_id
        from switch_core.management.schemas import (
            DefinitionV1,
            SkillV1,
            assignment_entry,
            stored_definition,
        )

        # Freshly dumped DefinitionV1 omits empty/None `files`.
        defn = DefinitionV1(
            provider="claude",
            skills=[
                SkillV1(name="switch-buddy", content="# Buddy"),
                SkillV1(
                    name="with-files",
                    content="# With files",
                    files={"ref.md": "hello"},
                ),
            ],
        )
        dumped = defn.model_dump()
        assert "files" not in dumped["skills"][0]
        assert dumped["skills"][1]["files"] == {"ref.md": "hello"}

        # Already-stored definitions containing legacy `files: None` are stripped
        # in both `stored_definition` and `assignment_entry`.
        async with session_factory() as session:
            alice = await add_user(session, name="alice9")
            agent = await add_agent(session, name="buddy-legacy", owner_id=alice.id)
            row = AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=agent.id,
                owner_id=alice.id,
                controller_id=None,
                desired_state="running",
                revision=1,
                definition={
                    "provider": "claude",
                    "model": None,
                    "instructions": "",
                    "auto_approve": False,
                    "directory": None,
                    "isolation": "shared",
                    "skills": [
                        {"name": "switch-buddy", "content": "# Buddy", "files": None},
                        {"name": "empty-dict", "content": "# Empty", "files": {}},
                    ],
                },
            )
            session.add(row)
            await session.flush()
            cleaned = stored_definition(row.definition)
            assert all("files" not in s for s in cleaned["skills"])
            entry = assignment_entry(
                row, agent, workspace_archived=False, room_settings={}
            )
            assert all("files" not in s for s in entry["definition"]["skills"])


class TestSkillsPhase2PR1Routes:
    async def test_zip_import_confirm_edited_since_import_and_reimport_diff(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        import io
        import json
        import zipfile
        from types import SimpleNamespace

        from starlette.requests import Request

        from switch_core.gateway.skills import (
            import_skill,
            reimport_skill,
        )

        def _zip_bytes(items: list[tuple[str, str]]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for name, text in items:
                    zf.writestr(name, text)
            return buf.getvalue()

        def _multipart_request(
            zip_data: bytes, fields: dict[str, str], filename: str = "skill.zip"
        ) -> Request:
            boundary = "----testboundary123"
            body = bytearray()
            for k, v in fields.items():
                body.extend(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                )
            body.extend(
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/zip\r\n\r\n'.encode()
            )
            body.extend(zip_data)
            body.extend(f"\r\n--{boundary}--\r\n".encode())
            raw = bytes(body)
            sent = False

            async def receive() -> dict[str, object]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                return {"type": "http.request", "body": b"", "more_body": False}

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/gateway/skills/import",
                "headers": [
                    (
                        b"content-type",
                        f"multipart/form-data; boundary={boundary}".encode(),
                    )
                ],
            }
            return Request(scope, receive)

        cfg: Any = SimpleNamespace(
            feature_flags={"skills_github_import": False},
            outbound_allowed_private_hosts="",
        )
        v1_zip = _zip_bytes(
            [
                (
                    "SKILL.md",
                    "---\nname: release-kit\ndescription: v1\n---\n\n# Release kit\n",
                ),
                ("notes.md", "v1 notes"),
                ("old.md", "to be removed"),
                ("scripts/run.sh", "echo nope"),
            ]
        )
        v2_zip = _zip_bytes(
            [
                (
                    "SKILL.md",
                    "---\nname: renamed-kit\ndescription: v2\n---\n\n# Release kit v2\n",
                ),
                ("notes.md", "v2 notes"),
                ("new.md", "brand new"),
            ]
        )

        async with session_factory() as session:
            alice = await add_user(session, name="alice-p2")
            agent = await add_agent(session, name="rel-bot", owner_id=alice.id)

            # Step 1: skipped file requires confirmation (200) and writes nothing.
            r1 = await import_skill(
                _multipart_request(v1_zip, {}),
                alice,
                session,
                session_factory,
                _SKILL_STORE,
                cfg,
            )
            assert r1.status_code == 200
            p1 = json.loads(bytes(r1.body))
            assert p1["requires_confirmation"] is True
            assert len(p1["skipped_files"]) == 1
            assert p1["skipped_files"][0]["path"] == "scripts/run.sh"
            assert await list_skills(alice, session, _SKILL_STORE) == []

            # Step 2: confirm_skipped=true persists (201) with edited_since_import=False.
            r2 = await import_skill(
                _multipart_request(v1_zip, {"confirm_skipped": "true"}),
                alice,
                session,
                session_factory,
                _SKILL_STORE,
                cfg,
            )
            assert r2.status_code == 201
            created = json.loads(bytes(r2.body))
            assert created["slug"] == "release-kit"
            assert created["edited_since_import"] is False
            assert created["source_kind"] == "zip"

            await attach_skill_to_agent(
                agent.id, created["id"], alice, session, _AGENT_STORE, _SKILL_STORE
            )

            # Manual edit flips edited_since_import to True.
            edited = await update_skill(
                created["id"],
                SkillUpdateRequest(
                    files={"notes.md": "edited by hand", "old.md": "to be removed"}
                ),
                alice,
                session,
                _SKILL_STORE,
                session_factory,
            )
            assert edited.edited_since_import is True

            # Re-import without confirm=true ALWAYS returns confirmation with diff & edited_since_import.
            r3 = await reimport_skill(
                created["id"],
                _multipart_request(v2_zip, {}),
                alice,
                session,
                session_factory,
                _SKILL_STORE,
                cfg,
            )
            assert r3.status_code == 200
            p3 = json.loads(bytes(r3.body))
            assert p3["requires_confirmation"] is True
            assert p3["edited_since_import"] is True
            assert p3["renamed_from"] == "renamed-kit"
            assert p3["diff"] == {"changed": 2, "added": 1, "removed": 1}

            # Re-import with confirm=true preserves id/slug/attachments and resets edited_since_import.
            r4 = await reimport_skill(
                created["id"],
                _multipart_request(v2_zip, {"confirm": "true"}),
                alice,
                session,
                session_factory,
                _SKILL_STORE,
                cfg,
            )
            assert r4.status_code == 200
            p4 = json.loads(bytes(r4.body))
            assert p4["id"] == created["id"]
            assert p4["slug"] == "release-kit"
            assert p4["edited_since_import"] is False
            assert "name: release-kit" in p4["content"]
            assert len(p4["attached_agents"]) == 1
            assert p4["attached_agents"][0]["id"] == agent.id

    async def test_chunked_trust_check_blocks_past_20k_and_records_errored(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.models import require_tenant_id
        from switch_core.trust.client import TrustCheckResult, TrustFinding
        from switch_core.trust.skills import (
            SkillTrustBlockedError,
            check_skill_bundle_trust,
            skills_trust_session_id,
        )

        class _FakeTrustClient:
            def __init__(self, mode: str) -> None:
                self.mode = mode
                self.seen_room_ids: list[str] = []
                self.chunk_count = 0

            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(
                self,
                *,
                tenant_id: str,
                role: str,
                room_id: str,
                content: str,
            ) -> TrustCheckResult:
                self.seen_room_ids.append(room_id)
                self.chunk_count += 1
                if self.mode == "block_secret" and "SECRET_PAYLOAD" in content:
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
                if self.mode == "partial_error" and self.chunk_count == 2:
                    return TrustCheckResult(
                        outcome="errored", policy_id="p1", policy_name="Default"
                    )
                if self.mode == "alert" and "FLAG_ME" in content:
                    return TrustCheckResult(
                        outcome="alerted",
                        policy_id="p1",
                        policy_name="Default",
                        findings=(
                            TrustFinding(
                                category="pii",
                                detector_name="email",
                                severity="medium",
                            ),
                        ),
                    )
                return TrustCheckResult(
                    outcome="ok", policy_id="p1", policy_name="Default"
                )

        tenant_id = require_tenant_id()
        # Payload placed at char 22,000 (past 20k limit) is caught by chunking.
        long_body = ("a" * 22_000) + "SECRET_PAYLOAD" + ("b" * 100)
        client_block = _FakeTrustClient("block_secret")
        with pytest.raises(SkillTrustBlockedError) as exc:
            await check_skill_bundle_trust(
                sessions=session_factory,
                tenant_id=tenant_id,
                slug="big-skill",
                title="Big",
                description="desc",
                content=long_body,
                files={},
                client=client_block,  # type: ignore[arg-type]
            )
        assert exc.value.file_path == "SKILL.md"
        assert all(
            rid == skills_trust_session_id(tenant_id)
            for rid in client_block.seen_room_ids
        )

        # Partial error saves as "errored", never "clean".
        client_err = _FakeTrustClient("partial_error")
        outcome_err = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug="err-skill",
            title="Err",
            description="desc",
            content="safe content",
            files={"a.md": "more"},
            client=client_err,  # type: ignore[arg-type]
        )
        assert outcome_err.status == "errored"

        # Alerted verdict saves as "alerted" with note.
        client_alert = _FakeTrustClient("alert")
        outcome_alert = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug="alert-skill",
            title="Alert",
            description="FLAG_ME in description",
            content="safe body",
            files={},
            client=client_alert,  # type: ignore[arg-type]
        )
        assert outcome_alert.status == "alerted"
        assert outcome_alert.note is not None

    async def test_github_three_gate_settings_org_preserves_workspace_value(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from types import SimpleNamespace

        from sqlalchemy import select

        from switch_core.db.models import (
            AuditEvent,
            Organization,
            OrganizationAuditEvent,
            OrganizationMember,
            Tenant,
            require_tenant_id,
        )
        from switch_core.db.stores.organization_store import OrganizationStore
        from switch_core.gateway.skills import (
            SkillsGitHubImportToggleRequest,
            get_organization_skills_settings,
            get_workspace_skills_settings,
            update_organization_skills_settings,
            update_workspace_skills_settings,
        )

        org_store = OrganizationStore()
        cfg_off: Any = SimpleNamespace(
            feature_flags={"skills_github_import": False},
            outbound_allowed_private_hosts="",
        )
        cfg_on: Any = SimpleNamespace(
            feature_flags={"skills_github_import": True},
            outbound_allowed_private_hosts="",
        )

        async with session_factory() as session:
            admin = await add_user(session, name="org-admin")
            tenant = await session.get(Tenant, require_tenant_id())
            assert tenant is not None
            org = Organization(slug="acme-p2", name="Acme")
            session.add(org)
            await session.flush()
            tenant.organization_id = org.id
            session.add(
                OrganizationMember(
                    organization_id=org.id, user_id=admin.id, role="org_admin"
                )
            )
            await session.commit()

            # Flag off -> effective github_import_enabled is False.
            s_off = await get_workspace_skills_settings(admin, session, cfg_off)
            assert s_off.server_flag_enabled is False
            assert s_off.github_import_enabled is False

            # Flag on -> effective is True (both org and workspace default True).
            s_on = await get_workspace_skills_settings(admin, session, cfg_on)
            assert s_on.server_flag_enabled is True
            assert s_on.github_import_enabled is True

            # Turn org off -> workspace effective becomes False, workspace own value stays True!
            org_off = await update_organization_skills_settings(
                SkillsGitHubImportToggleRequest(github_import_enabled=False),
                admin,
                session,
                _USER_STORE,
                org_store,
                cfg_on,
            )
            assert org_off.github_import_enabled is False
            ws_after_org_off = await get_workspace_skills_settings(
                admin, session, cfg_on
            )
            assert ws_after_org_off.org_github_import_enabled is False
            assert ws_after_org_off.workspace_github_import_enabled is True
            assert ws_after_org_off.github_import_enabled is False

            # Workspace admin cannot turn workspace on while org is off.
            with pytest.raises(HTTPException) as exc:
                await update_workspace_skills_settings(
                    SkillsGitHubImportToggleRequest(github_import_enabled=True),
                    admin,
                    session,
                    cfg_on,
                )
            assert exc.value.status_code == 403

            # Turning org back on restores workspace's True value.
            await update_organization_skills_settings(
                SkillsGitHubImportToggleRequest(github_import_enabled=True),
                admin,
                session,
                _USER_STORE,
                org_store,
                cfg_on,
            )
            ws_restored = await get_workspace_skills_settings(admin, session, cfg_on)
            assert ws_restored.github_import_enabled is True

            # Workspace admin toggles workspace off and writes audit event.
            ws_off = await update_workspace_skills_settings(
                SkillsGitHubImportToggleRequest(github_import_enabled=False),
                admin,
                session,
                cfg_on,
            )
            assert ws_off.github_import_enabled is False

            org_read = await get_organization_skills_settings(
                admin, session, _USER_STORE, org_store, cfg_on
            )
            assert org_read.github_import_enabled is True

            ws_audits = list(
                (
                    await session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.tenant_id == tenant.id,
                            AuditEvent.action
                            == "workspace_skills.github_import_changed",
                        )
                    )
                ).all()
            )
            assert len(ws_audits) >= 1
            org_audits = list(
                (
                    await session.scalars(
                        select(OrganizationAuditEvent).where(
                            OrganizationAuditEvent.organization_id == org.id,
                            OrganizationAuditEvent.action
                            == "organization.skills_github_import_changed",
                        )
                    )
                ).all()
            )
            assert len(org_audits) >= 2
