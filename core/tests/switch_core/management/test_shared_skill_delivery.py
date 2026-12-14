"""A shared skill on someone else's agent: what its device is sent.

Grace's agent runs on Grace's device and has Ada's shared skill. Ada's save
has to raise the numbers Grace's device compares when it next asks for its
assignment, or a device that was off at the time would never catch up. When
Ada stops sharing, the agent goes on with the copy Grace keeps, and is only
restarted if that copy had to take another short name.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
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
    skills = {s["name"]: s["content"] for s in entry["definition"]["skills"]}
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
        assert "name: checklist-2\n" in kept[2]["checklist-2"]
        assert kept[2]["checklist-2"] == before[2]["checklist"].replace(
            "name: checklist\n", "name: checklist-2\n"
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
