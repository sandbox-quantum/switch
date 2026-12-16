"""Tests for MVP Library skills storage and gateway routes (CHOO-4950 item 2)."""

from __future__ import annotations

import asyncio
import io
import zipfile
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import yaml
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skill_validation
from switch_core.body_limit import BodyLimit
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import (
    AgentDefinition,
    Skill,
    SkillBlob,
    SkillFile,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.app import create_gateway_app
from switch_core.gateway.auth import get_current_user, require_admin
from switch_core.gateway.dependencies import (
    get_session,
    get_session_factory,
    get_system_session,
)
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
    DefinitionV1,
    SkillV1,
    assignment_entry,
    stored_definition,
)
from switch_core.organization_directory import LocalDirectory
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, SkillLimits, set_skill_limits
from switch_core.skill_validation import (
    MAX_SKILL_DESCRIPTION_CHARS,
    render_skill_markdown,
)
from switch_core.tenant_context import tenant_scope
from tests.lock_waits import until_blocked_by
from tests.route_cache import cached_routes
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.test_config_teams_app import _config

MAX_SKILL_EXTRA_FILES = DEFAULT_SKILL_LIMITS.max_extra_files
MAX_SKILL_TOTAL_BYTES = DEFAULT_SKILL_LIMITS.max_total_bytes
MAX_SKILLS = DEFAULT_SKILL_LIMITS.max_skills_per_agent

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
            await session.commit()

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
            await session.commit()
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
            await session.commit()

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
            await session.commit()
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
            await session.commit()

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
            await session.commit()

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
                SimpleNamespace(  # type: ignore[arg-type]
                    session_factory=session_factory,
                    config=SimpleNamespace(feature_flags={"skills": True}),
                )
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

            # With the `skills` flag off, only the template's skill is served.
            init_operations_protocol(
                SimpleNamespace(  # type: ignore[arg-type]
                    session_factory=session_factory,
                    config=SimpleNamespace(feature_flags={}),
                )
            )
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                assert "# Built-in" in (await read_skill("builtin-guide"))["content"]
                with pytest.raises(ValueError, match="Skills are turned off"):
                    await read_skill("release-checklist")

    async def test_binary_file_rejected_and_concurrent_blob_delete_preserved(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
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
            await setup_session.commit()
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

        async def session_b_create(a_delete: asyncio.Task[None]) -> bool:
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
                # B's rows stay uncommitted until A's delete is waiting on them.
                a_waited = await until_blocked_by(s_b, a_delete)
                await s_b.commit()
                return a_waited

        async def session_a_delete() -> None:
            await b_flushed.wait()
            async with session_factory() as s_a:
                await _SKILL_STORE.delete(s_a, skill_a.id)
                await s_a.commit()

        a_delete = asyncio.create_task(session_a_delete())
        a_waited = await session_b_create(a_delete)
        await a_delete
        assert a_waited, "the delete finished without meeting B's open transaction"

        assert skill_b_id is not None
        async with session_factory() as verify_session:
            bundle_b = await _SKILL_STORE.get_bundle(verify_session, skill_b_id)
            assert bundle_b is not None
            assert bundle_b.files == shared_extra
            assert "# Body" in bundle_b.content

    async def test_corrupt_skill_blob_is_skipped_without_stalling_other_agents(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice8")
            agent_bad = await add_agent(session, name="bad-agent", owner_id=alice.id)
            agent_good = await add_agent(session, name="good-agent", owner_id=alice.id)
            await session.commit()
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


def _zip_bytes(entries: list[tuple[str, str | bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class _YamlSpy:
    """Stands in for the name `yaml` inside `skill_validation`, the one module that
    parses a SKILL.md header, and records which of PyYAML's two entry points were
    handed which header.

    The header guard is in layers: size and nesting depth are checked before
    PyYAML sees the text, and anchors and aliases are refused while `yaml.parse`
    reads it, before `yaml.compose` builds anything they could blow up. Which
    layer refused a header is what these calls show; how long it took is not
    asserted, as that changes with the machine.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(yaml, name)

    def parse(self, stream: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(("parse", stream))
        return yaml.parse(stream, *args, **kwargs)

    def compose(self, stream: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(("compose", stream))
        return yaml.compose(stream, *args, **kwargs)

    def reached(self, fragment: str) -> set[str]:
        """The entry points handed a header that contains `fragment`."""
        return {name for name, header in self.calls if fragment in header}


def _gateway_client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_ref: list[User],
    tenant_id_ref: list[str] | None = None,
    feature_flags_enabled: str = "skills",
) -> httpx.AsyncClient:
    config = _config(
        gateway_public_url="http://test",
        feature_flags_enabled=feature_flags_enabled,
    )
    # Inside the route cache, FastAPI analyses the gateway's routes once per
    # process rather than once per app.
    with cached_routes():
        gw: Any = create_gateway_app(
            agent_store=_AGENT_STORE,
            room_store=MagicMock(),
            room_group_store=MagicMock(),
            room_service=MagicMock(),
            chat_service=MagicMock(),
            bridge_store=MagicMock(),
            client_lifecycle=MagicMock(),
            collab_lifecycle=MagicMock(),
            event_buffer=MagicMock(),
            session_factory=session_factory,
            user_store=_USER_STORE,
            user_changes=MagicMock(),
            external_user_store=MagicMock(),
            api_key_store=MagicMock(),
            invitation_store=MagicMock(),
            join_domain_store=MagicMock(),
            organization_store=OrganizationStore(),
            organization_directory=LocalDirectory(),
            template_store=MagicMock(),
            usage_store=MagicMock(),
            budget_store=MagicMock(),
            resource_service=MagicMock(),
            protocol=MagicMock(),
            install_service=None,
            invite_mailer=None,
            connector_apps=MagicMock(**{"github_app.return_value": None}),
            config=config,
            trust_connection_check=MagicMock(),
        )

    async def _db_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            if tenant_id_ref is not None:
                with tenant_scope(tenant_id_ref[0]):
                    yield s
            else:
                yield s

    def _current_user() -> User:
        return user_ref[0]

    def _admin_user() -> User:
        u = user_ref[0]
        if u.role != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        return u

    gw.dependency_overrides[get_session] = _db_session
    gw.dependency_overrides[get_system_session] = _db_session
    gw.dependency_overrides[get_session_factory] = lambda: session_factory
    gw.dependency_overrides[get_current_user] = _current_user
    gw.dependency_overrides[require_admin] = _admin_user

    root = FastAPI()
    root.mount("/gateway", gw)
    guarded = BodyLimit(
        root,
        request_max_bytes=4 * 1024 * 1024,
        upload_max_bytes=26 * 1024 * 1024,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded),
        base_url="http://test",
        headers={"origin": "http://test"},
    )


class TestSkillsPhase2RealApp:
    async def test_limits_endpoint_and_configurable_limits(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-limits")
            await session.commit()

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r = await client.get("/gateway/skills/limits")
            assert r.status_code == 200
            data = r.json()
            assert data == DEFAULT_SKILL_LIMITS.as_dict()

            set_skill_limits(
                SkillLimits(upload_max_bytes=2 * 1024 * 1024, max_extra_files=5)
            )
            try:
                r2 = await client.get("/gateway/skills/limits")
                assert r2.status_code == 200
                assert r2.json()["upload_max_bytes"] == 2 * 1024 * 1024
                assert r2.json()["max_extra_files"] == 5
            finally:
                set_skill_limits(DEFAULT_SKILL_LIMITS)

    async def test_import_reimport_preview_sha_body_cap_and_scripts_through_app(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-app")
            agent = await add_agent(session, name="app-bot", owner_id=alice.id)
            await session.commit()

        user_ref = [alice]
        v1_zip = _zip_bytes(
            [
                (
                    "SKILL.md",
                    "---\nname: release-kit\ndescription: Written description\n---\n\n# Release kit\n",
                ),
                ("notes.md", "v1 notes"),
                ("old.md", "to be removed"),
                ("scripts/run.sh", "#!/bin/sh\necho ok\n"),
                ("page.html", "<html>skipped</html>"),
            ]
        )
        v2_zip_no_desc = _zip_bytes(
            [
                (
                    "SKILL.md",
                    "---\nname: renamed-kit\n---\n\n# Release kit v2\n",
                ),
                ("notes.md", "v2 notes"),
                ("new.md", "brand new"),
            ]
        )

        async with _gateway_client(session_factory, user_ref=user_ref) as client:
            # 1. JSON body (parked GitHub import) is refused with 415.
            r_json = await client.post(
                "/gateway/skills/import",
                json={"url": "https://github.com/octocat/hello-world"},
            )
            assert r_json.status_code == 415

            # 2. Body cap: >4 MiB multipart zip passes /gateway/skills/import (not 413),
            # while >26 MiB is rejected with 413 by BodyLimit.
            big_buf = io.BytesIO()
            with zipfile.ZipFile(big_buf, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("SKILL.md", "---\nname: big-zip\n---\n# Big\n")
                zf.writestr("assets/pad.bin", b"\x00" * (5 * 1024 * 1024))
            big_zip = big_buf.getvalue()
            assert len(big_zip) > 4 * 1024 * 1024
            r_big = await client.post(
                "/gateway/skills/import",
                files={"file": ("big.zip", big_zip, "application/zip")},
            )
            assert r_big.status_code == 200, r_big.text
            assert r_big.json()["requires_confirmation"] is True

            r_over = await client.post(
                "/gateway/skills/import",
                content=b"x" * (26 * 1024 * 1024 + 1024),
                headers={"content-type": "application/octet-stream"},
            )
            assert r_over.status_code == 413

            # 3. Step 1 preview returns preview_sha256, keeps scripts/run.sh, skips page.html.
            r1 = await client.post(
                "/gateway/skills/import",
                files={"file": ("skill.zip", v1_zip, "application/zip")},
            )
            assert r1.status_code == 200
            p1 = r1.json()
            assert p1["requires_confirmation"] is True
            assert p1["preview_sha256"]
            assert [s["path"] for s in p1["skipped_files"]] == ["page.html"]
            assert any(f["path"] == "scripts/run.sh" for f in p1["files"])

            # 3b. Confirming a DIFFERENT zip with zip 1's preview_sha256 -> 409 preview_changed!
            r_swap = await client.post(
                "/gateway/skills/import",
                data={
                    "confirm": "true",
                    "confirm_skipped": "true",
                    "preview_sha256": p1["preview_sha256"],
                },
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r_swap.status_code == 409
            assert r_swap.json()["detail"]["error_code"] == "preview_changed"

            # 4. Step 2 confirm with matching preview_sha256 persists skill + script.
            r2 = await client.post(
                "/gateway/skills/import",
                data={
                    "confirm": "true",
                    "confirm_skipped": "true",
                    "preview_sha256": p1["preview_sha256"],
                    "title": "My Custom Title",
                },
                files={"file": ("skill.zip", v1_zip, "application/zip")},
            )
            assert r2.status_code == 201, r2.text
            created = r2.json()
            assert created["slug"] == "release-kit"
            assert created["title"] == "My Custom Title"
            assert created["description"] == "Written description"
            assert "scripts/run.sh" in created["files"]
            assert created["imported_at"] is not None
            assert created["edited_since_import"] is False

            # Attach to agent and manually edit to flip edited_since_import.
            async with session_factory() as s:
                await attach_skill_to_agent(
                    agent.id, created["id"], alice, s, _AGENT_STORE, _SKILL_STORE
                )
            r_edit = await client.patch(
                f"/gateway/skills/{created['id']}",
                json={
                    "files": {
                        "notes.md": "edited by hand",
                        "old.md": "to be removed",
                        "scripts/run.sh": "#!/bin/sh\necho ok\n",
                    }
                },
            )
            assert r_edit.status_code == 200
            assert r_edit.json()["edited_since_import"] is True

            # 5. Re-import preview returns preview_sha256.
            r3 = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r3.status_code == 200, r3.text
            p3 = r3.json()
            assert p3["requires_confirmation"] is True
            assert p3["preview_sha256"]
            assert p3["edited_since_import"] is True
            assert p3["renamed_from"] == "renamed-kit"
            assert p3["description_preserved"] is True

            # 6. Edit between preview and confirm -> 409 preview_changed, edit preserved!
            r_between = await client.patch(
                f"/gateway/skills/{created['id']}",
                json={
                    "files": {
                        "notes.md": "edited between preview and confirm",
                        "mine.md": "keep me",
                    }
                },
            )
            assert r_between.status_code == 200

            r_stale = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                data={"confirm": "true", "preview_sha256": p3["preview_sha256"]},
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["detail"]["error_code"] == "preview_changed"

            # Verify edit and mine.md were NOT lost!
            r_check = await client.get(f"/gateway/skills/{created['id']}")
            assert r_check.json()["files"]["mine.md"] == "keep me"

            # 6b. Missing preview_sha256 on reimport confirm -> 409 preview_changed.
            r_missing = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                data={"confirm": "true"},
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r_missing.status_code == 409

            # 7. Fresh preview + confirm succeeds, keeps title & description, resets edited_since_import.
            r3_fresh = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r3_fresh.status_code == 200
            r4 = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                data={
                    "confirm": "true",
                    "preview_sha256": r3_fresh.json()["preview_sha256"],
                },
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r4.status_code == 200, r4.text
            p4 = r4.json()
            assert p4["title"] == "My Custom Title"
            assert p4["description"] == "Written description"
            assert p4["slug"] == "release-kit"
            assert p4["edited_since_import"] is False
            assert len(p4["attached_agents"]) == 1

    async def test_unusual_frontmatter_refused_at_save_and_skipped_at_delivery(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-fm")
            agent = await add_agent(session, name="fm-bot", owner_id=alice.id)
            await session.commit()

        bad_headers = [
            "---\n{name: flow, description: nope}\n---\n# Hi\n",
            "---\n  name: indented\n  description: nope\n---\n# Hi\n",
            "---\nname: list-desc\ndescription:\n- a\n- b\n---\n# Hi\n",
            "---\n? name\n: other\ndescription: nope\n---\n# Hi\n",
        ]

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            for idx, bad in enumerate(bad_headers):
                r_create = await client.post(
                    "/gateway/skills",
                    json={"slug": f"bad-fm-{idx}", "content": bad},
                )
                assert r_create.status_code == 422, (
                    f"Expected 422 for {bad!r}: {r_create.text}"
                )

            r_good = await client.post(
                "/gateway/skills",
                json={"slug": "healthy-skill", "content": "# Healthy\nWorks fine.\n"},
            )
            assert r_good.status_code == 201
            good_id = r_good.json()["id"]

            # PATCH with bad header is also refused with 422.
            r_patch_bad = await client.patch(
                f"/gateway/skills/{good_id}",
                json={"content": bad_headers[0]},
            )
            assert r_patch_bad.status_code == 422

        # Directly insert a pre-existing broken skill in DB and attach both to the agent;
        # read_skill must skip the broken one with a warning and still read the healthy one!
        async with session_factory() as session:
            broken_row = Skill(
                tenant_id=require_tenant_id(),
                slug="broken-stored",
                title="Broken",
                description="bad",
                owner_id=alice.id,
            )
            broken = await _SKILL_STORE.create_with_files(
                session,
                broken_row,
                content=bad_headers[0],
                files={},
            )
            await session.commit()
            await attach_skill_to_agent(
                agent.id, broken.skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            await attach_skill_to_agent(
                agent.id, good_id, alice, session, _AGENT_STORE, _SKILL_STORE
            )

        init_operations_protocol(
            SimpleNamespace(
                session_factory=session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
            )  # type: ignore[arg-type]
        )
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            res = await read_skill("healthy-skill")
            assert "Works fine." in res["content"]

    async def test_noop_patch_and_concurrent_updates_never_500(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-race")
            await session.commit()

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r = await client.post(
                "/gateway/skills",
                json={
                    "slug": "race-skill",
                    "title": "Race Skill",
                    "description": "Desc",
                    "content": "---\nname: race-skill\ndescription: Desc\n---\n\n# Body\n",
                    "files": {"a.md": "v0"},
                },
            )
            assert r.status_code == 201
            skill_id = r.json()["id"]
            initial_updated_at = r.json()["updated_at"]

            # No-op PATCH returns 200 without changing updated_at.
            r_noop = await client.patch(
                f"/gateway/skills/{skill_id}",
                json={"title": "Race Skill"},
            )
            assert r_noop.status_code == 200
            assert r_noop.json()["updated_at"] == initial_updated_at

            # 8 overlapping PATCHes serialize cleanly (200 or 409, never 500).
            async def _patch(i: int) -> int:
                resp = await client.patch(
                    f"/gateway/skills/{skill_id}",
                    json={"files": {"a.md": f"v{i}", f"f{i}.md": f"body {i}"}},
                )
                return resp.status_code

            statuses = await asyncio.gather(*(_patch(i) for i in range(8)))
            assert all(code in {200, 409} for code in statuses), statuses
            assert statuses.count(200) >= 1

            # Skill remains readable after concurrent writes.
            r_after = await client.get(f"/gateway/skills/{skill_id}")
            assert r_after.status_code == 200

    async def test_cross_workspace_404(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-ws", role="admin")
            main_tenant_id = require_tenant_id()
            other_tenant = Tenant(slug="other-ws", name="Other Workspace")
            session.add(other_tenant)
            await session.commit()
            other_tenant_id = other_tenant.id

        tenant_ref = [main_tenant_id]
        async with _gateway_client(
            session_factory, user_ref=[alice], tenant_id_ref=tenant_ref
        ) as client:
            r_create = await client.post(
                "/gateway/skills",
                json={"slug": "ws-isolated", "content": "# Isolated\n"},
            )
            assert r_create.status_code == 201
            skill_id = r_create.json()["id"]
            tenant_ref[0] = other_tenant_id
            assert (await client.get(f"/gateway/skills/{skill_id}")).status_code == 404
            tenant_ref[0] = main_tenant_id

    async def test_legacy_disallowed_file_can_still_be_read_and_edited(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        inline = SkillV1(
            name="legacy-inline",
            content="# Legacy\n",
            files={"pages/old.html": "<h1>hi</h1>"},
        )
        assert inline.files == {"pages/old.html": "<h1>hi</h1>"}

        async with session_factory() as session:
            alice = await add_user(session, name="alice-legacy")
            agent = await add_agent(session, name="legacy-bot", owner_id=alice.id)
            legacy_skill = Skill(
                tenant_id=require_tenant_id(),
                slug="legacy-lib",
                title="Legacy Lib",
                description="Old skill",
                owner_id=alice.id,
            )
            created = await _SKILL_STORE.create_with_files(
                session,
                legacy_skill,
                content="---\nname: legacy-lib\n---\n# Legacy\n",
                files={"pages/old.html": "<h1>legacy</h1>"},
            )
            await session.commit()
            await attach_skill_to_agent(
                agent.id, created.skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            skill_id = created.skill.id

        init_operations_protocol(
            SimpleNamespace(
                session_factory=session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
            )  # type: ignore[arg-type]
        )
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            res = await read_skill("legacy-lib", "pages/old.html")
            assert res["content"] == "<h1>legacy</h1>"

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r_ok = await client.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "content": "# Updated legacy\n",
                    "files": {
                        "pages/old.html": "<h1>legacy</h1>",
                        "notes.md": "new allowed file",
                        "scripts/run.py": "print('scripts now allowed')\n",
                    },
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            assert "pages/old.html" in r_ok.json()["files"]
            assert "scripts/run.py" in r_ok.json()["files"]

            # Adding a brand-new disallowed file (.html) is rejected with 422.
            r_bad = await client.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "files": {
                        "pages/old.html": "<h1>legacy</h1>",
                        "pages/new.html": "<h1>nope</h1>",
                    },
                },
            )
            assert r_bad.status_code == 422

    async def test_overlong_path_and_skill_md_prefix_rejected_with_422(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-longpath")
            await session.commit()

        long_seg = f"{'a' * 256}.md"
        long_total = "/".join(["d" * 100 for _ in range(6)]) + "/note.md"

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            # SKILL.md/x.md rejected on create
            r_sd = await client.post(
                "/gateway/skills",
                json={
                    "slug": "skill-md-dir",
                    "content": "# Hi\n",
                    "files": {"SKILL.md/x.md": "nope"},
                },
            )
            assert r_sd.status_code == 422

            for bad_path in (long_seg, long_total):
                r_save = await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "long-path-save",
                        "content": "# Hi\n",
                        "files": {bad_path: "hello"},
                    },
                )
                assert r_save.status_code == 422, r_save.text
                assert bad_path in r_save.text

                z = _zip_bytes(
                    [
                        ("SKILL.md", "---\nname: long-zip\n---\n# Hi\n"),
                        (bad_path, "hello"),
                    ]
                )
                for extra in ({"preview": "true"}, {"confirm_skipped": "true"}):
                    r_imp = await client.post(
                        "/gateway/skills/import",
                        data=extra,
                        files={"file": ("long.zip", z, "application/zip")},
                    )
                    assert r_imp.status_code == 422, r_imp.text
                    assert bad_path in r_imp.text

    async def test_pr1_skill_routes_return_404_when_skills_flag_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-flag-off")
            await session.commit()

        async with _gateway_client(
            session_factory,
            user_ref=[alice],
            feature_flags_enabled="",
        ) as client:
            assert (await client.get("/gateway/skills/limits")).status_code == 404
            z = _zip_bytes([("SKILL.md", "---\nname: off-test\n---\n# Hi\n")])
            assert (
                await client.post(
                    "/gateway/skills/import",
                    data={"preview": "true"},
                    files={"file": ("s.zip", z, "application/zip")},
                )
            ).status_code == 404
            assert (
                await client.post(
                    "/gateway/skills/00000000-0000-0000-0000-000000000001/reimport",
                    data={"preview": "true"},
                    files={"file": ("s.zip", z, "application/zip")},
                )
            ).status_code == 404

    async def test_header_dos_deep_nesting_title_unicode_and_delivery_warning(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-hardening")
            agent = await add_agent(session, name="hardening-bot", owner_id=alice.id)
            await session.commit()

        spy = _YamlSpy()
        monkeypatch.setattr(skill_validation, "yaml", spy)
        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            # The spy is wired: a header the guard lets through reaches PyYAML.
            r_plain = await client.post(
                "/gateway/skills",
                json={
                    "slug": "plain-hdr",
                    "content": "---\nname: plain-hdr\ndescription: Plain.\n---\n# P\n",
                },
            )
            assert r_plain.status_code == 201, r_plain.text
            assert spy.reached("plain-hdr") == {"parse", "compose"}

            # B1: large YAML header (>8 KiB) refused for its size, before PyYAML
            # reads any of it.
            big_header = (
                "---\nname: big-hdr\nitems:\n" + ("- x\n" * 3000) + "---\n# Big\n"
            )
            r_big = await client.post(
                "/gateway/skills", json={"slug": "big-hdr", "content": big_header}
            )
            assert r_big.status_code == 422
            assert "header must be at most" in r_big.text
            assert spy.reached("big-hdr") == set()

            # S2: deeply nested header refused for its depth, also before PyYAML
            # (no RecursionError 500)
            deep = (
                "---\nname: deep-hdr\nk: "
                + ("[" * 500)
                + "1"
                + ("]" * 500)
                + "\n---\n# D\n"
            )
            r_deep = await client.post(
                "/gateway/skills", json={"slug": "deep-hdr", "content": deep}
            )
            assert r_deep.status_code == 422
            assert "nesting is too deep" in r_deep.text
            assert spy.reached("deep-hdr") == set()

            # Title: NUL and >200 chars refused with 422
            assert (
                await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "bad-title-1",
                        "title": "a\x00b",
                        "content": "# Hi\n",
                    },
                )
            ).status_code == 422
            assert (
                await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "bad-title-2",
                        "title": "x" * 201,
                        "content": "# Hi\n",
                    },
                )
            ).status_code == 422

            # S4: Unicode bidi/invisible/DEL refused
            for bad_name in ("notes\u202etxt.sh", "a\u200bb.sh", "a\x7fb.sh"):
                r_uni = await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "uni-bad",
                        "content": "# Hi\n",
                        "files": {bad_name: "echo hi\n"},
                    },
                )
                assert r_uni.status_code == 422, bad_name

            # Import preview marks runnable files and omits source_url
            z = _zip_bytes(
                [
                    ("SKILL.md", "---\nname: run-prev\ndescription: Run\n---\n# Run\n"),
                    ("scripts/go.sh", "#!/bin/sh\necho ok\n"),
                    ("notes.md", "hi\n"),
                ]
            )
            r_prev = await client.post(
                "/gateway/skills/import",
                data={"preview": "true"},
                files={"file": ("run.zip", z, "application/zip")},
            )
            assert r_prev.status_code == 200
            prev_body = r_prev.json()
            assert "source_url" not in prev_body
            by_path = {f["path"]: f for f in prev_body["files"]}
            assert by_path["scripts/go.sh"]["runnable"] is True
            assert by_path["notes.md"]["runnable"] is False

        # Legacy unrenderable row: delivery skips with one-line log (no skill text),
        # and list/detail expose delivery_warning.
        secret_marker = "SUPER_SECRET_SKILL_BODY_MARKER_999"
        async with session_factory() as session:
            bad_skill = Skill(
                tenant_id=require_tenant_id(),
                slug="legacy-bad-hdr",
                title="Legacy Bad",
                description="Old",
                owner_id=alice.id,
            )
            created_bad = await _SKILL_STORE.create_with_files(
                session,
                bad_skill,
                content=f"---\n{{name: {secret_marker}}}\n---\n# {secret_marker}\n",
                files={},
            )
            await session.commit()
            await attach_skill_to_agent(
                agent.id,
                created_bad.skill.id,
                alice,
                session,
                _AGENT_STORE,
                _SKILL_STORE,
            )

        caplog.clear()
        init_operations_protocol(
            SimpleNamespace(
                session_factory=session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
            )  # type: ignore[arg-type]
        )
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            with pytest.raises(ValueError, match="not attached"):
                await read_skill("legacy-bad-hdr")
        assert secret_marker not in caplog.text

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r_list = await client.get("/gateway/skills")
            assert r_list.status_code == 200
            listed = next(s for s in r_list.json() if s["slug"] == "legacy-bad-hdr")
            assert "source_url" not in listed
            assert listed["delivery_warning"]
            r_det = await client.get(f"/gateway/skills/{created_bad.skill.id}")
            assert r_det.status_code == 200
            assert r_det.json()["delivery_warning"]

    async def test_concurrent_attach_respects_per_agent_limit(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-race")
            agent = await add_agent(session, name="race-bot", owner_id=alice.id)
            await session.commit()

        prev = SkillLimits()
        set_skill_limits(SkillLimits(max_skills_per_agent=2))
        try:
            async with _gateway_client(session_factory, user_ref=[alice]) as client:
                ids: list[str] = []
                for i in range(4):
                    r = await client.post(
                        "/gateway/skills",
                        json={"slug": f"race-sk-{i}", "content": f"# Skill {i}\n"},
                    )
                    assert r.status_code == 201
                    ids.append(r.json()["id"])

                async def _attach(sid: str) -> int:
                    resp = await client.post(f"/gateway/agents/{agent.id}/skills/{sid}")
                    return resp.status_code

                codes = await asyncio.gather(*(_attach(sid) for sid in ids))
                assert all(c in {201, 422, 409} for c in codes), codes
                assert codes.count(201) <= 2

                r_after = await client.get(f"/gateway/agents/{agent.id}/skills")
                assert r_after.status_code == 200
                assert len(r_after.json()) <= 2
        finally:
            set_skill_limits(prev)

    def test_skill_limits_cross_validation(self) -> None:
        SkillLimits().validate(request_max_bytes=4 * 1024 * 1024)
        with pytest.raises(ValueError, match="SKILL_MAX_FILE_BYTES"):
            SkillLimits(
                max_file_bytes=512 * 1024, max_total_bytes=256 * 1024
            ).validate()
        with pytest.raises(ValueError, match="SKILL_MAX_TOTAL_BYTES"):
            SkillLimits(
                max_total_bytes=30 * 1024 * 1024, upload_max_bytes=25 * 1024 * 1024
            ).validate()
        with pytest.raises(ValueError, match="REQUEST_MAX_BYTES"):
            SkillLimits(max_total_bytes=4 * 1024 * 1024).validate(
                request_max_bytes=4 * 1024 * 1024
            )

    async def test_yaml_anchor_and_alias_bombs_rejected_before_compose_through_routes(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _make_alias_bomb(levels: int, fanout: int) -> str:
            lines = ["---", "name: bomb-skill", "description: test", "a0: &a0 x"]
            for i in range(1, levels + 1):
                refs = ", ".join(f"*a{i - 1}" for _ in range(fanout))
                lines.append(f"a{i}: &a{i} [{refs}]")
            lines.extend(["---", "", "# Body", ""])
            return "\n".join(lines)

        shapes = [
            ("small-273b", _make_alias_bomb(6, 6)),
            ("medium-337b", _make_alias_bomb(8, 6)),
            ("large-1800b", _make_alias_bomb(15, 20)),
        ]

        async with session_factory() as session:
            alice = await add_user(session, name="alice-alias")
            agent = await add_agent(session, name="alias-bot", owner_id=alice.id)
            await session.commit()

        # Anchors and aliases are refused while `yaml.parse` reads the header, so
        # `yaml.compose`, which is what a bomb would blow up, is never called.
        spy = _YamlSpy()
        monkeypatch.setattr(skill_validation, "yaml", spy)

        def _bomb_reached() -> set[str]:
            """Where the bomb's header got to since the last look."""
            reached = spy.reached("a0: &a0 x")
            spy.calls.clear()
            return reached

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            # Legitimate skill with & and * inside a quoted string still succeeds,
            # and shows the spy is wired: its header is parsed and composed.
            r_ok = await client.post(
                "/gateway/skills",
                json={
                    "slug": "normal-ampersand",
                    "description": "use &foo and *bar",
                    "content": '---\nname: normal-ampersand\ndescription: "use &foo and *bar"\n---\n\n# OK\n',
                },
            )
            assert r_ok.status_code == 201, r_ok.text
            skill_id = r_ok.json()["id"]
            assert spy.reached("normal-ampersand") == {"parse", "compose"}

            for label, payload in shapes:
                r_create = await client.post(
                    "/gateway/skills",
                    json={"slug": "bomb-skill", "content": payload},
                )
                assert r_create.status_code == 422, (label, r_create.text)
                assert "anchors or aliases" in r_create.text
                assert _bomb_reached() == {"parse"}, label

                r_patch = await client.patch(
                    f"/gateway/skills/{skill_id}",
                    json={"content": payload},
                )
                assert r_patch.status_code == 422, (label, r_patch.text)
                assert "anchors or aliases" in r_patch.text
                assert _bomb_reached() == {"parse"}, label

            # The import route refuses the alias bomb the same way.
            bomb_zip = _zip_bytes([("SKILL.md", shapes[1][1])])
            r_imp = await client.post(
                "/gateway/skills/import",
                files={"file": ("bomb.zip", bomb_zip, "application/zip")},
            )
            assert r_imp.status_code == 422, r_imp.text
            assert "anchors or aliases" in r_imp.text
            assert _bomb_reached() == {"parse"}

        # A row stored before the guard existed, holding an alias bomb, is not
        # composed by a cold list or by read_skill either. The render cache is
        # emptied first, so the list below has to judge the header itself.
        with skill_validation._RENDER_CACHE_LOCK:
            skill_validation._RENDER_CACHE.clear()
        async with session_factory() as session:
            legacy_row = Skill(
                slug="legacy-alias-bomb",
                title="Legacy Alias Bomb",
                description="legacy",
                owner_id=alice.id,
            )
            legacy = await _SKILL_STORE.create_with_files(
                session,
                legacy_row,
                content=shapes[1][1],
                files={},
            )
            await session.commit()
            await attach_skill_to_agent(
                agent.id,
                legacy.skill.id,
                alice,
                session,
                _AGENT_STORE,
                _SKILL_STORE,
            )

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r_list = await client.get("/gateway/skills")
            assert r_list.status_code == 200
            listed = next(s for s in r_list.json() if s["slug"] == "legacy-alias-bomb")
            assert "anchors or aliases" in listed["delivery_warning"]
            assert _bomb_reached() == {"parse"}

        # read_skill skips an attached skill it cannot render, so it answers
        # "not attached". The list above left its verdict in the render cache,
        # which read_skill shares, so that goes first or nothing is judged here.
        with skill_validation._RENDER_CACHE_LOCK:
            skill_validation._RENDER_CACHE.clear()
        init_operations_protocol(
            SimpleNamespace(
                session_factory=session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
            )  # type: ignore[arg-type]
        )
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            with pytest.raises(ValueError, match="not attached"):
                await read_skill("legacy-alias-bomb")
        assert _bomb_reached() == {"parse"}

    async def test_round2_over_limit_patch_crafted_imports_and_unicode_guards(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        import struct

        async with session_factory() as session:
            alice = await add_user(session, name="alice-r2")
            await session.commit()

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            # 1. Create a skill, then lower limits below its size -> description-only
            #    and title-only PATCHes must still succeed with 200.
            big_body = "# Big\n" + ("word " * 1200)
            r_create = await client.post(
                "/gateway/skills",
                json={
                    "slug": "over-limit-sk",
                    "title": "Over Limit",
                    "description": "Original desc",
                    "content": f"---\nname: over-limit-sk\ndescription: Original desc\n---\n\n{big_body}\n",
                    "files": {"notes.md": "x" * 3000},
                },
            )
            assert r_create.status_code == 201, r_create.text
            sid = r_create.json()["id"]

            prev = SkillLimits()
            set_skill_limits(
                SkillLimits(
                    max_skill_bytes=1024,
                    max_file_bytes=512,
                    max_total_bytes=2048,
                )
            )
            try:
                r_desc = await client.patch(
                    f"/gateway/skills/{sid}",
                    json={"description": "Updated description only"},
                )
                assert r_desc.status_code == 200, r_desc.text
                assert r_desc.json()["description"] == "Updated description only"

                r_title = await client.patch(
                    f"/gateway/skills/{sid}",
                    json={"title": "Updated Title"},
                )
                assert r_title.status_code == 200, r_title.text
                assert r_title.json()["title"] == "Updated Title"
            finally:
                set_skill_limits(prev)

            # 2. Crafted inputs return 400/422 (never 500):
            # (a) Multipart with no valid boundary -> 400
            r_mp = await client.post(
                "/gateway/skills/import",
                content=b"not-a-multipart-body",
                headers={"content-type": "multipart/form-data"},
            )
            assert r_mp.status_code == 400, r_mp.text

            # (b) Zip with cd_offset beyond EOF -> 422
            bad_off = struct.pack(
                "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, 46, 999_999, 0
            )
            r_off = await client.post(
                "/gateway/skills/import",
                files={"file": ("bad.zip", bad_off, "application/zip")},
            )
            assert r_off.status_code == 422, r_off.text

            # (c) Zip with corrupt LZMA member -> 422
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_LZMA) as zf:
                zf.writestr("SKILL.md", "---\nname: lz\ndescription: d\n---\n# hi\n")
            raw = bytearray(buf.getvalue())
            fn_len, ex_len = struct.unpack_from("<HH", raw, 26)
            ds = 30 + fn_len + ex_len
            raw[ds : ds + 8] = b"\xff\x00\xff\x00\xff\x00\xff\x00"
            r_lz = await client.post(
                "/gateway/skills/import",
                files={"file": ("lz.zip", bytes(raw), "application/zip")},
            )
            assert r_lz.status_code == 422, r_lz.text

            # 3. Deceptive Unicode path chars and bidi/control title chars -> 422
            for bad_name in (
                "a\u2028b.md",
                "a\u2029b.md",
                "a\u00a0b.md",
                "a\u3164b.md",
            ):
                r_path = await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "bad-u-path",
                        "content": "# hi\n",
                        "files": {bad_name: "ok"},
                    },
                )
                assert r_path.status_code == 422, (bad_name, r_path.text)

            for bad_title in (
                "Bad\u202eTitle",
                "Line\nBreak",
                "Esc\x1bSeq",
                "\u200d",
                "\u200c \u200d",
            ):
                r_bt = await client.post(
                    "/gateway/skills",
                    json={"slug": "bad-title", "title": bad_title, "content": "# hi\n"},
                )
                assert r_bt.status_code == 422, (bad_title, r_bt.text)

            # ZWNJ (U+200C, Persian/Hindi) and ZWJ (U+200D, family emoji) are allowed in titles.
            for ok_slug, ok_title in (
                (
                    "emoji-title",
                    "Team \U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466 Guide",
                ),
                ("persian-title", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"),
            ):
                r_gt = await client.post(
                    "/gateway/skills",
                    json={"slug": ok_slug, "title": ok_title, "content": "# hi\n"},
                )
                assert r_gt.status_code == 201, (ok_title, r_gt.text)
                assert r_gt.json()["title"] == ok_title

            # 4. Specific delivery warning names the actual cause (not generic "invalid YAML").
            async with session_factory() as s:
                dup_row = Skill(
                    slug="dup-key-legacy",
                    title="Dup Key",
                    description="d",
                    owner_id=alice.id,
                )
                await _SKILL_STORE.create_with_files(
                    s,
                    dup_row,
                    content="---\nname: dup-key-legacy\nname: dup-key-legacy\ndescription: d\n---\n# hi\n",
                    files={},
                )
                await s.commit()

            r_list = await client.get("/gateway/skills")
            assert r_list.status_code == 200
            dup = next(x for x in r_list.json() if x["slug"] == "dup-key-legacy")
            assert dup["delivery_warning"]
            assert "duplicate key" in dup["delivery_warning"]
