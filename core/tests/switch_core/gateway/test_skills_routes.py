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
    delete_skill,
    detach_skill_from_agent,
)
from switch_core.gateway.skills import (
    attach_skill_to_agent as _route_attach_skill_to_agent,
)
from switch_core.gateway.skills import (
    create_skill as _route_create_skill,
)
from switch_core.gateway.skills import (
    get_skill as _route_get_skill,
)
from switch_core.gateway.skills import (
    list_agent_skills as _route_list_agent_skills,
)
from switch_core.gateway.skills import (
    list_skills as _route_list_skills,
)
from switch_core.gateway.skills import (
    update_skill as _route_update_skill,
)
from switch_core.management.schemas import (
    MAX_SKILL_EXTRA_FILES,
    MAX_SKILL_TOTAL_BYTES,
)
from switch_core.trust.client import NullTrustClient
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()
_AGENT_STORE = AgentStore()
_USER_STORE = UserStore()
_NULL_TRUST = NullTrustClient()


def _factory_for(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=session.bind, expire_on_commit=False)


async def list_skills(user, session, store):
    return await _route_list_skills(user, session, store, _factory_for(session))


async def get_skill(skill_id, user, session, store, user_store):
    return await _route_get_skill(
        skill_id, user, session, store, user_store, _factory_for(session)
    )


async def list_agent_skills(agent_id, user, session, agent_store, store):
    return await _route_list_agent_skills(
        agent_id, user, session, agent_store, store, _factory_for(session)
    )


async def attach_skill_to_agent(agent_id, skill_id, user, session, agent_store, store):
    return await _route_attach_skill_to_agent(
        agent_id, skill_id, user, session, agent_store, store, _factory_for(session)
    )


async def create_skill(body, user, session, store):
    return await _route_create_skill(
        body,
        user,
        session,
        store,
        _NULL_TRUST,
        _factory_for(session),
    )


async def update_skill(skill_id, body, user, session, store):
    return await _route_update_skill(
        skill_id,
        body,
        user,
        session,
        store,
        _NULL_TRUST,
        _factory_for(session),
    )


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
                    row, agent, workspace_archived=False, attached_skills=wire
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
                SimpleNamespace(session_factory=session_factory, telemetry=None)  # type: ignore[arg-type]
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
            entry = assignment_entry(row, agent, workspace_archived=False)
            assert all("files" not in s for s in entry["definition"]["skills"])

    async def test_unrenderable_skill_frontmatter_is_skipped_in_assignment(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from sqlalchemy import select, update

        from switch_core.bridges.agent.auth import ControllerPrincipal
        from switch_core.db.models import (
            AgentController,
            AgentDefinition,
            SkillBlob,
            SkillFile,
            require_tenant_id,
        )
        from switch_core.management.schemas import ISOLATED_SKILLS_FEATURE
        from switch_core.management.service import ManagementService

        async with session_factory() as session:
            alice = await add_user(session, name="alice10")
            tenant_id = require_tenant_id()
            controller = AgentController(
                id="ctrl-bad-fm",
                tenant_id=tenant_id,
                owner_id=alice.id,
                name="ctrl-bad-fm",
                kind="console",
                features=[ISOLATED_SKILLS_FEATURE],
            )
            session.add(controller)
            agent = await add_agent(session, name="assign-agent", owner_id=alice.id)
            defn_row = AgentDefinition(
                tenant_id=tenant_id,
                agent_id=agent.id,
                owner_id=alice.id,
                controller_id=controller.id,
                desired_state="running",
                revision=1,
                definition={
                    "provider": "claude",
                    "model": None,
                    "instructions": "",
                    "auto_approve": False,
                    "directory": None,
                    "isolation": "shared",
                    "skills": [],
                },
            )
            session.add(defn_row)
            bad_skill = await create_skill(
                SkillCreateRequest(slug="broken-fm", content="# Will be corrupted"),
                alice,
                session,
                _SKILL_STORE,
            )
            good_skill = await create_skill(
                SkillCreateRequest(slug="healthy-skill", content="# Healthy"),
                alice,
                session,
                _SKILL_STORE,
            )
            await attach_skill_to_agent(
                agent.id, bad_skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            await attach_skill_to_agent(
                agent.id, good_skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            # Directly overwrite bad_skill's stored SKILL.md blob with flow-style frontmatter
            # that cannot be rendered safely.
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
                .values(
                    data=b"---\n{name: broken-fm, description: bad}\n---\n# Broken\n"
                )
            )
            await session.flush()

            from switch_core.db.stores.agent_controller_store import (
                AgentControllerStore,
            )
            from switch_core.db.stores.agent_definition_store import (
                AgentDefinitionStore,
            )

            svc = ManagementService.__new__(ManagementService)
            svc.controllers = AgentControllerStore()
            svc.definitions = AgentDefinitionStore()
            principal = ControllerPrincipal(
                controller_id=controller.id,
                owner_id=alice.id,
                tenant_id=tenant_id,
                key_id=None,
            )
            with caplog.at_level(logging.WARNING):
                result = await svc.assignment(session, principal)

            assert len(result["agents"]) == 1
            delivered_names = [
                s["name"] for s in result["agents"][0]["definition"]["skills"]
            ]
            assert delivered_names == ["healthy-skill"]
            assert any(
                "Skipping unrenderable skill" in r.message for r in caplog.records
            )
