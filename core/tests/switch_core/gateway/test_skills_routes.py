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
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.body_limit import BodyLimit
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import (
    AgentDefinition,
    AuditEvent,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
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
    MAX_SKILL_EXTRA_FILES,
    MAX_SKILL_TOTAL_BYTES,
    DefinitionV1,
    SkillV1,
    assignment_entry,
    stored_definition,
)
from switch_core.observability.catalogue import TRUST_CHECK_FAILURES
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.organization_directory import LocalDirectory
from switch_core.skill_validation import (
    MAX_SKILL_DESCRIPTION_CHARS,
    MAX_SKILLS,
    render_skill_markdown,
)
from switch_core.tenant_context import tenant_scope
from switch_core.trust.client import (
    GuardrailsRefusedError,
    GuardrailsTimeoutError,
    NullTrustClient,
    TrustCheckResult,
    TrustFinding,
)
from switch_core.trust.skills import (
    SkillTrustBlockedError,
    check_skill_bundle_trust,
    set_skills_trust_client,
    skills_trust_session_id,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.test_config_teams_app import _config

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
                session_factory,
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
                    session_factory,
                )
            assert dup_exc.value.status_code == 409

            bob_skill = await create_skill(
                SkillCreateRequest(slug="release-checklist", content="# Bob's copy"),
                bob,
                session,
                _SKILL_STORE,
                session_factory,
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
                    session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
            )
            s2 = await create_skill(
                SkillCreateRequest(slug="one-too-many", content="# Extra"),
                alice,
                session,
                _SKILL_STORE,
                session_factory,
            )

            # Attaching a skill whose slug clashes with a built-in skill is refused (409).
            clash_skill = await create_skill(
                SkillCreateRequest(slug="sys-0", content="# Clash"),
                alice,
                session,
                _SKILL_STORE,
                session_factory,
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
                    session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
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
                session_factory,
            )
            good_skill = await create_skill(
                SkillCreateRequest(slug="good-skill", content="# Good"),
                alice,
                session,
                _SKILL_STORE,
                session_factory,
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


def _zip_bytes(items: list[tuple[str, str | bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in items:
            zf.writestr(name, data)
    return buf.getvalue()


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
        return TrustCheckResult(outcome="ok", policy_id="p1", policy_name="Default")


def _gateway_client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_ref: list[User],
    skills_github_import: bool = False,
    tenant_id_ref: list[str] | None = None,
) -> httpx.AsyncClient:
    config = _config(
        gateway_public_url="http://test",
        feature_flags_enabled="skills_github_import" if skills_github_import else "",
    )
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
    async def test_import_reimport_body_cap_flag_off_and_trust_through_app(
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
                ("scripts/run.sh", "echo nope"),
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

        async with _gateway_client(
            session_factory,
            user_ref=user_ref,
            skills_github_import=False,
        ) as client:
            # 1. Server flag off -> 403 on GitHub import (both preview and confirm).
            for confirm_flag in (False, True):
                resp = await client.post(
                    "/gateway/skills/import",
                    json={
                        "url": "https://github.com/octocat/hello-world",
                        "confirm_skipped": confirm_flag,
                    },
                )
                assert resp.status_code == 403, resp.text

            # 2. Body cap: >4 MiB multipart zip passes /gateway/skills/import (not 413),
            # while >26 MiB is rejected with 413 by BodyLimit.
            big_uncompressed = _zip_bytes(
                [
                    ("SKILL.md", "---\nname: big-zip\n---\n# Big\n"),
                    ("notes.md", "ok"),
                ]
            )
            # Pad with a 5 MiB stored dummy binary entry (skipped by importer, >4 MiB cap).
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
            assert big_uncompressed  # silence unused

            r_over = await client.post(
                "/gateway/skills/import",
                content=b"x" * (26 * 1024 * 1024 + 1024),
                headers={"content-type": "application/octet-stream"},
            )
            assert r_over.status_code == 413

            # 3. Step 1 preview returns skipped files without saving.
            r1 = await client.post(
                "/gateway/skills/import",
                files={"file": ("skill.zip", v1_zip, "application/zip")},
            )
            assert r1.status_code == 200
            p1 = r1.json()
            assert p1["requires_confirmation"] is True
            assert [s["path"] for s in p1["skipped_files"]] == ["scripts/run.sh"]

            # 4. Step 2 confirm persists with imported_at and custom title.
            r2 = await client.post(
                "/gateway/skills/import",
                data={"confirm_skipped": "true", "title": "My Custom Title"},
                files={"file": ("skill.zip", v1_zip, "application/zip")},
            )
            assert r2.status_code == 201, r2.text
            created = r2.json()
            assert created["slug"] == "release-kit"
            assert created["title"] == "My Custom Title"
            assert created["description"] == "Written description"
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
                    }
                },
            )
            assert r_edit.status_code == 200
            assert r_edit.json()["edited_since_import"] is True

            # 5. Server flag off -> 403 on GitHub reimport (both preview and confirm).
            for confirm_flag in (False, True):
                resp = await client.post(
                    f"/gateway/skills/{created['id']}/reimport",
                    json={
                        "url": "https://github.com/octocat/hello-world",
                        "confirm": confirm_flag,
                    },
                )
                assert resp.status_code == 403, resp.text

            # 6. Re-import preview preserves description_preserved & shows full file list.
            r3 = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r3.status_code == 200, r3.text
            p3 = r3.json()
            assert p3["requires_confirmation"] is True
            assert p3["edited_since_import"] is True
            assert p3["renamed_from"] == "renamed-kit"
            assert p3["description_preserved"] is True
            assert p3["diff"] == {"changed": 2, "added": 1, "removed": 1}

            # 7. Re-import confirm keeps title, preserves description, resets edited_since_import.
            r4 = await client.post(
                f"/gateway/skills/{created['id']}/reimport",
                data={"confirm": "true"},
                files={"file": ("skill-v2.zip", v2_zip_no_desc, "application/zip")},
            )
            assert r4.status_code == 200, r4.text
            p4 = r4.json()
            assert p4["title"] == "My Custom Title"
            assert p4["description"] == "Written description"
            assert p4["slug"] == "release-kit"
            assert p4["edited_since_import"] is False
            assert p4["imported_at"] is not None
            assert len(p4["attached_agents"]) == 1

            # 8. Switch Trust wired in running app: blocks secret + writes audit row naming skill.
            fake_block = _FakeTrustClient("block_secret")
            set_skills_trust_client(fake_block)  # type: ignore[arg-type]
            try:
                r_blocked = await client.post(
                    "/gateway/skills",
                    json={
                        "slug": "secret-skill",
                        "content": "# Bad\nSECRET_PAYLOAD\n",
                    },
                )
                assert r_blocked.status_code == 422
                detail = r_blocked.json()["detail"]
                assert detail["error_code"] == "trust_blocked"
                assert detail["file_path"] == "SKILL.md"
            finally:
                set_skills_trust_client(NullTrustClient())

            async with session_factory() as s:
                audit_rows = list(
                    (
                        await s.scalars(
                            select(AuditEvent).where(
                                AuditEvent.target_type == "skill",
                                AuditEvent.target_id == "secret-skill",
                            )
                        )
                    ).all()
                )
                assert len(audit_rows) >= 1

    async def test_admin_settings_routes_and_cross_workspace_404(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            admin = await add_user(session, name="org-admin", role="admin")
            member = await add_user(session, name="regular-member", role="user")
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
            other_tenant = Tenant(slug="other-ws", name="Other Workspace")
            session.add(other_tenant)
            await session.commit()
            other_tenant_id = other_tenant.id
            main_tenant_id = tenant.id

        user_ref: list[User] = [member]
        tenant_ref = [main_tenant_id]
        async with _gateway_client(
            session_factory,
            user_ref=user_ref,
            skills_github_import=True,
            tenant_id_ref=tenant_ref,
        ) as client:
            # Member can read workspace settings, but cannot toggle workspace or org settings.
            assert (await client.get("/gateway/skills/settings")).status_code == 200
            assert (
                await client.patch(
                    "/gateway/skills/settings", json={"github_import_enabled": False}
                )
            ).status_code == 403
            assert (
                await client.get("/gateway/organizations/current/skills-settings")
            ).status_code == 403
            assert (
                await client.patch(
                    "/gateway/organizations/current/skills-settings",
                    json={"github_import_enabled": False},
                )
            ).status_code == 403

            # Admin turns org off -> workspace effective becomes False, own value stays True.
            user_ref[0] = admin
            r_org_off = await client.patch(
                "/gateway/organizations/current/skills-settings",
                json={"github_import_enabled": False},
            )
            assert r_org_off.status_code == 200
            assert r_org_off.json()["github_import_enabled"] is False

            ws = (await client.get("/gateway/skills/settings")).json()
            assert ws["org_github_import_enabled"] is False
            assert ws["workspace_github_import_enabled"] is True
            assert ws["github_import_enabled"] is False

            # Workspace admin cannot turn workspace on while org is off.
            assert (
                await client.patch(
                    "/gateway/skills/settings", json={"github_import_enabled": True}
                )
            ).status_code == 403

            # Turning org back on restores workspace's True value.
            assert (
                await client.patch(
                    "/gateway/organizations/current/skills-settings",
                    json={"github_import_enabled": True},
                )
            ).status_code == 200
            assert (await client.get("/gateway/skills/settings")).json()[
                "github_import_enabled"
            ] is True

            # Workspace admin toggles workspace off and audit events are recorded.
            assert (
                await client.patch(
                    "/gateway/skills/settings", json={"github_import_enabled": False}
                )
            ).status_code == 200

            # Cross-workspace skill access returns 404.
            r_create = await client.post(
                "/gateway/skills",
                json={"slug": "ws-isolated", "content": "# Isolated\n"},
            )
            assert r_create.status_code == 201
            skill_id = r_create.json()["id"]
            tenant_ref[0] = other_tenant_id
            assert (await client.get(f"/gateway/skills/{skill_id}")).status_code == 404
            tenant_ref[0] = main_tenant_id

        async with session_factory() as session:
            ws_audits = list(
                (
                    await session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.tenant_id == main_tenant_id,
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

    async def test_legacy_disallowed_file_can_still_be_read_and_edited(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Inline SkillV1 with scripts/run.py still validates (only traversal check).
        inline = SkillV1(
            name="legacy-inline",
            content="# Legacy\n",
            files={"scripts/run.py": "print('hi')"},
        )
        assert inline.files == {"scripts/run.py": "print('hi')"}

        # Existing Library skill holding scripts/run.py in DB can be read by agent
        # and saved unchanged via PATCH, while adding a new disallowed path is 422.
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
                files={"scripts/run.py": "print('legacy')"},
            )
            await session.commit()
            await attach_skill_to_agent(
                agent.id, created.skill.id, alice, session, _AGENT_STORE, _SKILL_STORE
            )
            skill_id = created.skill.id

        init_operations_protocol(
            SimpleNamespace(session_factory=session_factory)  # type: ignore[arg-type]
        )
        with call_context(
            CallContext(agent_id=agent.id, session_key=None, session=None)
        ):
            res = await read_skill("legacy-lib", "scripts/run.py")
            assert res["content"] == "print('legacy')"

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            # Editing content while keeping existing scripts/run.py succeeds.
            r_ok = await client.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "content": "# Updated legacy\n",
                    "files": {
                        "scripts/run.py": "print('legacy')",
                        "notes.md": "new allowed file",
                    },
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            assert "scripts/run.py" in r_ok.json()["files"]

            # Adding a brand-new disallowed file is rejected with 422.
            r_bad = await client.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "files": {
                        "scripts/run.py": "print('legacy')",
                        "scripts/new.py": "print('nope')",
                    },
                },
            )
            assert r_bad.status_code == 422

    async def test_chunked_trust_check_blocks_past_20k_and_counts_failures(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        tenant_id = require_tenant_id()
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

        # Partial error saves as "errored" and increments TRUST_CHECK_FAILURES.
        registry = MetricsRegistry()
        install(registry)
        try:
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
            counted = {
                dict(point.attributes)["reason"]: point.value
                for payload in registry.collect()
                if payload.name == TRUST_CHECK_FAILURES.name
                for point in payload.numbers
            }
            assert counted.get("error") == 1
        finally:
            uninstall()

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

        # Client timeout/refused errors are counted with their own reasons,
        # and a deadline overrun is counted once (not twice).
        class _ErrorTrustClient:
            def __init__(self, exc: Exception | None, slow: bool = False) -> None:
                self.exc = exc
                self.slow = slow

            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(self, **_kwargs: Any) -> TrustCheckResult:
                if self.slow:
                    await asyncio.sleep(0.2)
                if self.exc is not None:
                    raise self.exc
                return TrustCheckResult(
                    outcome="ok", policy_id="p1", policy_name="Default"
                )

        registry2 = MetricsRegistry()
        install(registry2)
        try:
            await check_skill_bundle_trust(
                sessions=session_factory,
                tenant_id=tenant_id,
                slug="timeout-skill",
                title="T",
                description="d",
                content="c",
                files={},
                client=_ErrorTrustClient(GuardrailsTimeoutError("slow")),  # type: ignore[arg-type]
            )
            await check_skill_bundle_trust(
                sessions=session_factory,
                tenant_id=tenant_id,
                slug="refused-skill",
                title="R",
                description="d",
                content="c",
                files={},
                client=_ErrorTrustClient(
                    GuardrailsRefusedError("refused", status_code=503)
                ),  # type: ignore[arg-type]
            )
            await check_skill_bundle_trust(
                sessions=session_factory,
                tenant_id=tenant_id,
                slug="deadline-skill",
                title="D",
                description="d",
                content="c",
                files={"a.md": "1", "b.md": "2"},
                client=_ErrorTrustClient(None, slow=True),  # type: ignore[arg-type]
                deadline_seconds=0.05,
            )
            counted2 = {
                dict(point.attributes)["reason"]: point.value
                for payload in registry2.collect()
                if payload.name == TRUST_CHECK_FAILURES.name
                for point in payload.numbers
            }
            # Fail-fast: 1 timeout for GuardrailsTimeoutError + 1 for deadline overrun; 1 for refused.
            assert counted2.get("timeout") == 2
            assert counted2.get("refused") == 1
        finally:
            uninstall()

    async def test_trust_deadline_between_files_and_outage_fail_fast(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tenant_id = require_tenant_id()

        # Item 1: file 1 answers ok within the deadline, then the deadline expires
        # BEFORE file 2 starts. Remaining unchecked files must make the result
        # "errored", never "clean" or "alerted".
        now = [0.0]
        monkeypatch.setattr("switch_core.trust.skills.time.monotonic", lambda: now[0])

        class _BetweenFilesDeadlineClient:
            def __init__(self) -> None:
                self.calls = 0

            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(self, **_kwargs: Any) -> TrustCheckResult:
                self.calls += 1
                # Return ok, but advance the clock past the 10s deadline before the next segment.
                now[0] = 11.0
                return TrustCheckResult(
                    outcome="ok", policy_id="p1", policy_name="Default"
                )

        between_client = _BetweenFilesDeadlineClient()
        outcome_between = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug="between-files",
            title="Between",
            description="desc",
            content="# Main",
            files={"a.md": "1", "b.md": "2"},
            client=between_client,  # type: ignore[arg-type]
            deadline_seconds=10.0,
        )
        assert outcome_between.status == "errored"
        assert between_client.calls == 1
        monkeypatch.undo()

        # Item 4: on the first unavailable/errored file, stop checking immediately
        # and return "errored" without calling check() on the remaining files.
        class _OutageClient:
            def __init__(self, mode: str) -> None:
                self.mode = mode
                self.calls = 0

            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(self, **_kwargs: Any) -> TrustCheckResult:
                self.calls += 1
                if self.mode == "refused":
                    raise GuardrailsRefusedError("down", status_code=503)
                return TrustCheckResult(
                    outcome="errored", policy_id="p1", policy_name="Default"
                )

        for mode in ("refused", "errored"):
            outage = _OutageClient(mode)
            res = await check_skill_bundle_trust(
                sessions=session_factory,
                tenant_id=tenant_id,
                slug=f"outage-{mode}",
                title="Outage",
                description="desc",
                content="# Main",
                files={f"f{i}.md": f"body {i}" for i in range(5)},
                client=outage,  # type: ignore[arg-type]
            )
            assert res.status == "errored"
            assert outage.calls == 1

    async def test_overlong_path_rejected_with_422_on_save_preview_and_import(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-longpath")
            await session.commit()

        long_seg = f"{'a' * 256}.md"
        long_total = "/".join(["d" * 100 for _ in range(6)]) + "/note.md"

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            for bad_path in (long_seg, long_total):
                # 1. Save rejects with 422 naming the file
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

                # 2. Import preview and confirm both reject with 422 naming the file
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

    async def test_deleted_skill_during_trust_check_returns_404_not_500(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-del-race")
            await session.commit()

        class _DeleteMidTrustClient:
            def __init__(self, target_id: str) -> None:
                self.target_id = target_id
                self.deleted = False

            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(self, **_kwargs: Any) -> TrustCheckResult:
                if not self.deleted:
                    self.deleted = True
                    async with session_factory() as s:
                        await _SKILL_STORE.delete(s, self.target_id)
                        await s.commit()
                return TrustCheckResult(
                    outcome="ok", policy_id="p1", policy_name="Default"
                )

        async with _gateway_client(session_factory, user_ref=[alice]) as client:
            r_create = await client.post(
                "/gateway/skills",
                json={"slug": "race-skill", "content": "# Race\n"},
            )
            assert r_create.status_code == 201
            skill_id = r_create.json()["id"]

            set_skills_trust_client(_DeleteMidTrustClient(skill_id))  # type: ignore[arg-type]
            try:
                r_patch = await client.patch(
                    f"/gateway/skills/{skill_id}",
                    json={"content": "# Updated while deleted\n"},
                )
                assert r_patch.status_code == 404, r_patch.text
            finally:
                set_skills_trust_client(NullTrustClient())

            # Same check for re-import confirm.
            r_create2 = await client.post(
                "/gateway/skills",
                json={"slug": "race-reimport", "content": "# Race 2\n"},
            )
            assert r_create2.status_code == 201
            skill_id2 = r_create2.json()["id"]
            reimport_zip = _zip_bytes(
                [("SKILL.md", "---\nname: race-reimport\n---\n# v2\n")]
            )

            set_skills_trust_client(_DeleteMidTrustClient(skill_id2))  # type: ignore[arg-type]
            try:
                r_re = await client.post(
                    f"/gateway/skills/{skill_id2}/reimport",
                    data={"confirm": "true"},
                    files={"file": ("v2.zip", reimport_zip, "application/zip")},
                )
                assert r_re.status_code == 404, r_re.text
            finally:
                set_skills_trust_client(NullTrustClient())
