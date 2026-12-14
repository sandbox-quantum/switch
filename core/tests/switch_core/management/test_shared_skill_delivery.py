"""A shared skill on someone else's agent: the owner's save reaches it.

Grace's agent runs on Grace's device and has Ada's shared skill. Ada's save
has to raise the numbers Grace's device compares when it next asks for its
assignment, or a device that was off at the time would never catch up.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
    share_skill,
    update_skill,
)
from tests.switch_core.management.harness import (
    EnrolledController,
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


async def test_the_owners_save_reaches_another_persons_agent_and_sharing_restarts_none(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, grace)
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
            grace,
            name="grace-bot",
            controller_id=controller.controller_id,
            definition_body=definition(),
        )
        assert created.status_code == 201, created.text
        agent_id = created.json()["agent_id"]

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
