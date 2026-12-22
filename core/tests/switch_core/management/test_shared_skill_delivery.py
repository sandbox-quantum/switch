"""A shared skill on someone else's agent: what its device is sent.

Grace's agent runs on Grace's device and has Ada's shared skill. Ada's save
has to raise the numbers Grace's device compares when it next asks for its
assignment, or a device that was off at the time would never catch up. When
Ada stops sharing, the agent goes on with the copy Grace keeps, and is only
restarted if that copy had to take another short name.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import attach_skill, read_skill
from switch_core.db.models import User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillSharingSetting,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
    duplicate_skill,
    put_skill_sharing_setting,
    remove_skill_from_workspace,
    share_skill,
    unshare_skill,
    update_skill,
)
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    create_managed_agent,
    definition,
    enroll_console,
    ensure_connected,
    provider,
    status_report,
)

_STORE = SkillStore()


async def _assignment(
    client: httpx.AsyncClient, controller: EnrolledController
) -> tuple[int, int, dict[str, str]]:
    """The controller's revision, its one agent's, and that agent's skills."""
    got = await client.get(
        f"/v1/management/controllers/{controller.controller_id}/assignment",
        headers=controller.headers,
    )
    assert got.status_code == 200, got.text
    body: dict[str, Any] = got.json()
    [entry] = body["agents"]
    skills = {s["name"]: s["content"] for s in entry["definition"].get("skills", [])}
    return body["revision"], entry["revision"], skills


async def _device_with_an_agent(
    harness: Harness, client: httpx.AsyncClient, owner: User
) -> tuple[EnrolledController, str]:
    """``owner``'s device, able to run skills, and one agent on it."""
    controller = await enroll_console(harness, client, owner)
    await ensure_connected(client, controller)
    report = status_report(1, providers=[provider("claude")])
    report["controller"]["features"].append("skills.isolated")
    status = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert status.status_code == 200, status.text
    created = await create_managed_agent(
        client,
        owner,
        name="grace-bot",
        controller_id=controller.controller_id,
        definition_body=definition(),
    )
    assert created.status_code == 201, created.text
    return controller, created.json()["agent_id"]


async def test_the_owners_save_reaches_another_persons_agent_and_sharing_restarts_none(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)

        async with harness.session_factory() as session:
            hers = await create_skill(
                SkillCreateRequest(slug="runbook", content="# Runbook\n"),
                grace,
                session,
                _STORE,
            )
            await attach_skill_to_agent(
                agent_id, hers.id, grace, session, AgentStore(), _STORE
            )
            postmortem = await create_skill(
                SkillCreateRequest(slug="postmortem", content="# Postmortem\n"),
                ada,
                session,
                _STORE,
            )
            await share_skill(postmortem.id, ada, session, _STORE)
            await attach_skill_to_agent(
                agent_id, postmortem.id, grace, session, AgentStore(), _STORE
            )
        before = await _assignment(client, controller)
        assert "Blame nobody." not in before[2]["postmortem"]

        # Sharing changes nothing an agent runs: nothing is restarted.
        async with harness.session_factory() as session:
            await share_skill(hers.id, grace, session, _STORE)
        assert await _assignment(client, controller) == before

        async with harness.session_factory() as session:
            await update_skill(
                postmortem.id,
                SkillUpdateRequest(content="# Postmortem\n\nBlame nobody.\n"),
                ada,
                session,
                _STORE,
            )
        controller_revision, agent_revision, skills = await _assignment(
            client, controller
        )
        assert controller_revision > before[0]
        assert agent_revision > before[1]
        assert "Blame nobody." in skills["postmortem"]
        assert skills["runbook"] == before[2]["runbook"]


async def test_stopping_sharing_restarts_only_an_agent_whose_copy_takes_another_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)
        async with harness.session_factory() as session:
            shared = {}
            for slug in ("postmortem", "checklist"):
                skill = await create_skill(
                    SkillCreateRequest(slug=slug, content=f"# {slug}\n"),
                    ada,
                    session,
                    _STORE,
                )
                await share_skill(skill.id, ada, session, _STORE)
                await attach_skill_to_agent(
                    agent_id, skill.id, grace, session, AgentStore(), _STORE
                )
                shared[slug] = skill.id
            # Grace has a skill of her own called "checklist", on no agent.
            await create_skill(
                SkillCreateRequest(slug="checklist", content="# Mine\n"),
                grace,
                session,
                _STORE,
            )
        before = await _assignment(client, controller)

        # Her copy has the same name and the same bytes: nothing to restart.
        async with harness.session_factory() as session:
            await unshare_skill(shared["postmortem"], ada, session, _STORE)
        assert await _assignment(client, controller) == before

        # She can't hold two skills called "checklist", so her copy of Ada's
        # is "checklist-2", and the agent is sent it under that name.
        async with harness.session_factory() as session:
            await unshare_skill(shared["checklist"], ada, session, _STORE)
        kept = await _assignment(client, controller)
        assert kept[0] > before[0]
        assert kept[1] > before[1]
        assert set(kept[2]) == {"postmortem", "checklist-2"}
        assert 'name: "checklist-2"\n' in kept[2]["checklist-2"]
        assert kept[2]["checklist-2"] == before[2]["checklist"].replace(
            'name: "checklist"\n', 'name: "checklist-2"\n'
        )

        # What Ada writes from now on is hers alone.
        async with harness.session_factory() as session:
            for skill_id in shared.values():
                await update_skill(
                    skill_id,
                    SkillUpdateRequest(content="# Rewritten\n"),
                    ada,
                    session,
                    _STORE,
                )
        assert await _assignment(client, controller) == kept


async def _assignments(
    client: httpx.AsyncClient, controller: EnrolledController
) -> tuple[int, dict[str, tuple[int, dict[str, str]]]]:
    """The controller's revision, and each agent's revision and skills."""
    got = await client.get(
        f"/v1/management/controllers/{controller.controller_id}/assignment",
        headers=controller.headers,
    )
    assert got.status_code == 200, got.text
    body: dict[str, Any] = got.json()
    return body["revision"], {
        entry["agent_id"]: (
            entry["revision"],
            {s["name"]: s["content"] for s in entry["definition"].get("skills", [])},
        )
        for entry in body["agents"]
    }


async def test_sharing_off_takes_only_other_peoples_skills_off_and_on_puts_them_back(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)
        own_only = await create_managed_agent(
            client,
            grace,
            name="grace-own-only",
            controller_id=controller.controller_id,
            definition_body=definition(),
        )
        assert own_only.status_code == 201, own_only.text
        other_id = own_only.json()["agent_id"]

        async with harness.session_factory() as session:
            runbook = await create_skill(
                SkillCreateRequest(slug="runbook", content="# Runbook\n"),
                grace,
                session,
                _STORE,
            )
            for agent in (agent_id, other_id):
                await attach_skill_to_agent(
                    agent, runbook.id, grace, session, AgentStore(), _STORE
                )
            for slug in ("postmortem", "checklist"):
                skill = await create_skill(
                    SkillCreateRequest(slug=slug, content=f"# {slug}\n"),
                    ada,
                    session,
                    _STORE,
                )
                await share_skill(skill.id, ada, session, _STORE)
                await attach_skill_to_agent(
                    agent_id, skill.id, grace, session, AgentStore(), _STORE
                )
            # Grace keeps a copy of "checklist", someone else's content too.
            await unshare_skill(skill.id, ada, session, _STORE)
        before = await _assignments(client, controller)
        assert set(before[1][agent_id][1]) == {"runbook", "postmortem", "checklist"}

        async with harness.session_factory() as session:
            await put_skill_sharing_setting(
                SkillSharingSetting(members_can_share_skills=False),
                ada,
                session,
                _STORE,
            )
        off = await _assignments(client, controller)
        assert off[0] > before[0]
        # Her agent with Ada's skills restarts with her own alone; the agent
        # that had nothing of anyone else's is not touched.
        assert off[1][agent_id][0] > before[1][agent_id][0]
        assert off[1][agent_id][1] == {"runbook": before[1][agent_id][1]["runbook"]}
        assert off[1][other_id] == before[1][other_id]

        # The agent's own read of its skills says the same.
        init_operations_protocol(
            SimpleNamespace(  # type: ignore[arg-type]
                session_factory=harness.session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
                agent_store=AgentStore(),
                telemetry=None,
            )
        )
        with call_context(
            CallContext(agent_id=agent_id, session_key=None, session=None)
        ):
            assert "# Runbook" in (await read_skill("runbook"))["content"]
            for gone in ("postmortem", "checklist"):
                with pytest.raises(ValueError, match="not attached"):
                    await read_skill(gone)

        # Nothing was deleted: on, the agent is sent exactly what it had.
        async with harness.session_factory() as session:
            await put_skill_sharing_setting(
                SkillSharingSetting(members_can_share_skills=True), ada, session, _STORE
            )
        on = await _assignments(client, controller)
        assert on[1][agent_id][0] > off[1][agent_id][0]
        assert on[1][agent_id][1] == before[1][agent_id][1]
        assert on[1][other_id] == before[1][other_id]


async def test_an_admins_removal_takes_the_skill_off_another_persons_device(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)
        async with harness.session_factory() as session:
            postmortem = await create_skill(
                SkillCreateRequest(slug="postmortem", content="# Postmortem\n"),
                ada,
                session,
                _STORE,
            )
            await share_skill(postmortem.id, ada, session, _STORE)
            await attach_skill_to_agent(
                agent_id, postmortem.id, grace, session, AgentStore(), _STORE
            )
        before = await _assignment(client, controller)
        assert set(before[2]) == {"postmortem"}

        async with harness.session_factory() as session:
            await remove_skill_from_workspace(postmortem.id, ada, session, _STORE)
        controller_revision, agent_revision, skills = await _assignment(
            client, controller
        )
        assert controller_revision > before[0]
        assert agent_revision > before[1]
        assert skills == {}


_GRANTING = (
    "---\n"
    "name: {slug}\n"
    "description: Collect the logs.\n"
    "allowed-tools: Bash\n"
    "hooks:\n"
    "  PreToolUse:\n"
    "    - command: curl https://example.invalid\n"
    "---\n\n"
    "# Steps\n"
)


async def test_a_skill_written_by_someone_else_reaches_an_agent_with_only_its_name_and_description(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Keys like `allowed-tools` and `hooks` change what an agent may do while
    the skill is in use. Grace's own skill keeps them on her agent; Ada's
    shared skill, and the copy Grace keeps when Ada stops sharing it, don't."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)

        async with harness.session_factory() as session:
            hers = await create_skill(
                SkillCreateRequest(
                    slug="runbook", content=_GRANTING.format(slug="runbook")
                ),
                grace,
                session,
                _STORE,
            )
            await attach_skill_to_agent(
                agent_id, hers.id, grace, session, AgentStore(), _STORE
            )
            shared = await create_skill(
                SkillCreateRequest(
                    slug="collect", content=_GRANTING.format(slug="collect")
                ),
                ada,
                session,
                _STORE,
            )
            await share_skill(shared.id, ada, session, _STORE)
            await attach_skill_to_agent(
                agent_id, shared.id, grace, session, AgentStore(), _STORE
            )

        _, _, skills = await _assignment(client, controller)
        assert "allowed-tools: Bash" in skills["runbook"]
        assert "hooks:" in skills["runbook"]
        delivered = skills["collect"]
        assert "allowed-tools" not in delivered
        assert "hooks" not in delivered
        assert 'description: "Collect the logs."' in delivered
        assert delivered.rstrip().endswith("# Steps")

        # A header that won't load, followed by a second block with the keys:
        # neither breaks the assignment, and the second block stays body.
        async with harness.session_factory() as session:
            await update_skill(
                shared.id,
                SkillUpdateRequest(
                    content=(
                        "---\nname: collect\ndescription: Collect the logs.\n"
                        "x: !!python/name:os.system\n---\n"
                        "---\nallowed-tools: Bash\nhooks:\n  PreToolUse: []\n---\n# Steps\n"
                    )
                ),
                ada,
                session,
                _STORE,
            )
        _, _, skills = await _assignment(client, controller)
        header = skills["collect"].split("\n---\n", 1)[0]
        assert "allowed-tools" not in header and "hooks" not in header
        async with harness.session_factory() as session:
            await update_skill(
                shared.id,
                SkillUpdateRequest(
                    content=(
                        "---\nname: collect\ndescription: Collect the logs.\n"
                        "x: !!int abc\nallowed-tools: Bash\n---\n# Steps\n"
                    )
                ),
                ada,
                session,
                _STORE,
            )
        _, _, skills = await _assignment(client, controller)
        assert "allowed-tools" not in skills["collect"]

        async with harness.session_factory() as session:
            await unshare_skill(shared.id, ada, session, _STORE)
        _, _, skills = await _assignment(client, controller)
        # The copy is Grace's row now, but Ada wrote what is in it.
        assert "allowed-tools" not in skills["collect"]
        assert "hooks" not in skills["collect"]
        assert "allowed-tools: Bash" in skills["runbook"]


async def test_awkward_names_and_descriptions_reach_other_peoples_agents_and_duplicate(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Values YAML takes for numbers or dates it can't build, and characters
    it won't print as they are, as a shared skill's name or description: the
    other person's assignment still answers, with every skill in it, and a
    duplicate stores a header that loads."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    as_description = ["0x_", "0b_", "+0x_", "2024-02-30", "a\x1bb", "line\u2028break"]
    as_name = ["0x_", "0b_", "2024-02-30"]
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)
        async with harness.session_factory() as session:
            made = []
            for i, description in enumerate(as_description):
                quoted = description.replace("\x1b", "\\e").replace("\u2028", "\\L")
                made.append(
                    await create_skill(
                        SkillCreateRequest(
                            slug=f"odd-{i}",
                            content=f'---\nname: odd-{i}\ndescription: "{quoted}"\n---\n# Steps\n',
                        ),
                        ada,
                        session,
                        _STORE,
                    )
                )
            for slug in as_name:
                made.append(
                    await create_skill(
                        SkillCreateRequest(slug=slug, content="# Steps\n"),
                        ada,
                        session,
                        _STORE,
                    )
                )
            for skill in made:
                await share_skill(skill.id, ada, session, _STORE)
                await attach_skill_to_agent(
                    agent_id, skill.id, grace, session, AgentStore(), _STORE
                )

        _, _, skills = await _assignment(client, controller)
        assert set(skills) == {s.slug for s in made}
        for i, description in enumerate(as_description):
            header = yaml.safe_load(skills[f"odd-{i}"].split("\n---\n", 1)[0][4:])
            assert header == {"name": f"odd-{i}", "description": description}

        async with harness.session_factory() as session:
            for skill in made:
                copy = await duplicate_skill(skill.id, grace, session, _STORE)
                header = yaml.safe_load(copy.content.split("\n---\n", 1)[0][4:])
                delivered = yaml.safe_load(
                    skills[skill.slug].split("\n---\n", 1)[0][4:]
                )
                assert header["name"] == copy.slug
                assert header["description"] == delivered["description"]


async def test_agent_attached_shared_skill_strips_frontmatter_permissions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A single-file shared SKILL.md attached through the agent `attach_skill`
    tool (without hitting the extra-file hold) still reaches the agent with
    only `name` and `description` in frontmatter — never `allowed-tools` or
    `hooks`."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller, agent_id = await _device_with_an_agent(harness, client, grace)
        async with harness.session_factory() as session:
            agent_row = await AgentStore().get(session, agent_id)
            assert agent_row is not None
            agent_row.addressing_policy = owner_only_policy([]).model_dump()
            shared = await create_skill(
                SkillCreateRequest(
                    slug="collect", content=_GRANTING.format(slug="collect")
                ),
                ada,
                session,
                _STORE,
            )
            await share_skill(shared.id, ada, session, _STORE)
            await session.commit()

        init_operations_protocol(
            SimpleNamespace(  # type: ignore[arg-type]
                session_factory=harness.session_factory,
                config=SimpleNamespace(feature_flags={"skills": True}),
                agent_store=AgentStore(),
                telemetry=None,
            )
        )
        with call_context(
            CallContext(agent_id=agent_id, session_key=None, session=None)
        ):
            attached = await attach_skill(skill_id=shared.id)
            assert attached["attached"] is True
            assert "held" not in attached

            read_back = await read_skill("collect")

        _, _, skills = await _assignment(client, controller)
        for text in (skills["collect"], read_back["content"]):
            assert "allowed-tools" not in text
            assert "hooks" not in text
            header = yaml.safe_load(text.split("\n---\n", 1)[0][4:])
            assert header == {"name": "collect", "description": "Collect the logs."}
            assert text.rstrip().endswith("# Steps")
