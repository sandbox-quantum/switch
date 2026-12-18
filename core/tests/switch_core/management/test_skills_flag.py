"""The `skills` feature flag: off, no attached Library skill reaches an agent,
while a template's own skills (switch-buddy's) still do; on, both do. Nothing
saved is lost either way. (Off, the Library's routes are not mounted at all:
`scripts/e2e_surface.py` records them as behind the flag.)"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import SkillCreateRequest, create_skill
from tests.switch_core.management.harness import (
    add_member,
    build_harness,
    create_managed_agent,
    definition,
    enroll_console,
    ensure_connected,
    provider,
    status_report,
)

_TEMPLATE_SKILL = {
    "name": "buddy-playbook",
    "content": (
        "# Playbook\n"
        "<!-- if agent_secrets -->\nCall `request_secret`.\n<!-- end agent_secrets -->\n"
    ),
}


@pytest.mark.parametrize("skills_on", [False, True])
async def test_flag_gates_attached_library_skills_but_not_template_skills(
    session_factory: async_sessionmaker[AsyncSession], skills_on: bool
) -> None:
    harness = build_harness(session_factory, skills=skills_on)
    owner = await add_member(harness.session_factory, "ada")
    store = SkillStore()
    async with harness.client() as client:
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
            name="buddy",
            controller_id=controller.controller_id,
            definition_body=definition(skills=[_TEMPLATE_SKILL]),
        )
        assert created.status_code == 201, created.text
        agent_id = created.json()["agent_id"]

        # A skill saved and attached while the flag was on.
        async with harness.session_factory() as session:
            skill = await create_skill(
                SkillCreateRequest(
                    slug="release-checklist",
                    description="Release steps.",
                    content="# Release\n",
                ),
                owner,
                session,
                store,
            )
            await store.attach_to_agent(session, agent_id, skill.id)
            await session.commit()

        assignment = await client.get(
            f"/v1/management/controllers/{controller.controller_id}/assignment",
            headers=controller.headers,
        )

    [entry] = assignment.json()["agents"]
    delivered = sorted(s["name"] for s in entry["definition"]["skills"])
    expected = (
        ["buddy-playbook", "release-checklist"] if skills_on else ["buddy-playbook"]
    )
    assert delivered == expected
    # The agent_secrets flag is off, so the template skill's block on them is not sent.
    [playbook] = [
        s for s in entry["definition"]["skills"] if s["name"] == "buddy-playbook"
    ]
    assert playbook["content"] == "# Playbook\n"
    # Nothing is deleted while the flag is off.
    async with harness.session_factory() as session:
        assert [
            s.slug
            for s in await store.list_agent_skills(session, agent_id, sharing_on=True)
        ] == ["release-checklist"]
