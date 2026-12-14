"""Sharing a skill with the workspace, through the real gateway app.

Ada owns a skill and shares it; Grace attaches it to her own agent. What each
of them is told about the other, and what happens to someone who may not read
a skill at all, is what these check.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Tenant, TenantMember, User, require_tenant_id
from switch_core.skill_limits import SkillLimits, set_skill_limits
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_routes import _gateway_client

_NOT_FOUND = (404, {"detail": "Skill not found"})


async def _member(session: AsyncSession, name: str) -> User:
    user = await add_user(session, name=name)
    session.add(
        TenantMember(tenant_id=require_tenant_id(), user_id=user.id, role="member")
    )
    await session.flush()
    return user


async def _create(
    client: httpx.AsyncClient, slug: str = "postmortem", **fields: Any
) -> dict[str, Any]:
    created = await client.post(
        "/gateway/skills",
        json={"slug": slug, "title": "Postmortem", "content": "# Steps\n", **fields},
    )
    assert created.status_code == 201, created.text
    body: dict[str, Any] = created.json()
    return body


async def _share(client: httpx.AsyncClient, skill_id: str) -> httpx.Response:
    return await client.post(f"/gateway/skills/{skill_id}/share")


async def _attach(
    client: httpx.AsyncClient, agent_id: str, skill_id: str
) -> httpx.Response:
    return await client.post(f"/gateway/agents/{agent_id}/skills/{skill_id}")


def _answer(response: httpx.Response) -> tuple[int, Any]:
    return response.status_code, response.json()


async def test_a_shared_skill_tells_its_owner_how_many_use_it_and_never_who(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        ada_bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        created = await _create(client, files={"scripts/collect.sh": "#!/bin/sh\n"})
        skill_id = created["id"]
        assert (created["read_visibility"], created["can_edit"]) == ("private", True)

        shared = await _share(client, skill_id)
        assert shared.status_code == 200, shared.text
        assert shared.json()["read_visibility"] == "public"
        # Sharing is not an edit.
        assert shared.json()["updated_at"] == created["updated_at"]
        assert (await _attach(client, ada_bot.id, skill_id)).status_code == 201

        who[0] = grace
        # An older client asks for no scope and sees what it always did.
        assert (await client.get("/gateway/skills")).json() == []
        [listed] = (await client.get("/gateway/skills", params={"scope": "all"})).json()
        expected = {
            "id": skill_id,
            "owner_id": ada.id,
            "owner_name": "ada",
            "owner_in_workspace": True,
            "read_visibility": "public",
            "can_edit": False,
            "has_scripts": True,
            "attached_agents_count": 0,
            # How widely Ada's skill is used is not Grace's to know.
            "others_agents_count": None,
            "others_people_count": None,
            "kept": None,
        }
        assert {key: listed[key] for key in expected} == expected

        attached = await _attach(client, grace_bot.id, skill_id)
        assert attached.status_code == 201, attached.text
        hers = (await client.get(f"/gateway/skills/{skill_id}")).json()
        assert hers["files"] == {"scripts/collect.sh": "#!/bin/sh\n"}
        assert [a["id"] for a in hers["attached_agents"]] == [grace_bot.id]
        assert (hers["attached_agents_count"], hers["others_agents_count"]) == (1, None)
        [on_agent] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert (on_agent["id"], on_agent["owner_name"]) == (skill_id, "ada")

        # Reading is all she can do with it.
        path = f"/gateway/skills/{skill_id}"
        assert _answer(await client.patch(path, json={"content": "# Mine\n"})) == (
            _NOT_FOUND
        )
        assert _answer(await _share(client, skill_id)) == _NOT_FOUND
        assert _answer(await client.delete(path)) == _NOT_FOUND

        who[0] = ada
        told = [
            await client.get("/gateway/skills"),
            await client.get("/gateway/skills", params={"scope": "all"}),
            await client.get(path),
            await client.patch(path, json={"content": "# Steps\n\nBlame nobody.\n"}),
            await _share(client, skill_id),
        ]
        for response in told:
            assert response.status_code == 200, response.text
            for private in (grace_bot.id, grace.id, "grace"):
                assert private not in response.text
            body = response.json()
            summary = body[0] if isinstance(body, list) else body
            assert (
                summary["attached_agents_count"],
                summary["others_agents_count"],
                summary["others_people_count"],
            ) == (1, 1, 1)
        assert [a["id"] for a in told[2].json()["attached_agents"]] == [ada_bot.id]


async def test_a_skill_the_caller_may_not_read_looks_like_one_that_does_not_exist(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        here = require_tenant_id()
        elsewhere = Tenant(slug="other-ws", name="Other Workspace")
        session.add(elsewhere)
        await session.commit()
        with tenant_scope(elsewhere.id):
            far_bot = await add_agent(session, name="far-bot", owner_id=grace.id)
            await session.commit()

    who = [ada]
    workspace = [here]
    missing = str(uuid.uuid4())
    async with _gateway_client(
        session_factory, user_ref=who, tenant_id_ref=workspace
    ) as client:
        skill_id = (await _create(client))["id"]

        # Private: its id tells Grace nothing a made-up id would not.
        who[0] = grace
        for found in (skill_id, missing):
            assert _answer(await client.get(f"/gateway/skills/{found}")) == _NOT_FOUND
            assert _answer(await _attach(client, grace_bot.id, found)) == _NOT_FOUND

        who[0] = ada
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await client.get(f"/gateway/skills/{skill_id}")).status_code == 200

        # Shared means shared with this workspace, and no other.
        workspace[0] = elsewhere.id
        assert (
            await client.get("/gateway/skills", params={"scope": "all"})
        ).json() == []
        assert _answer(await client.get(f"/gateway/skills/{skill_id}")) == _NOT_FOUND
        assert _answer(await _attach(client, far_bot.id, skill_id)) == _NOT_FOUND


async def test_one_agent_takes_one_skill_per_short_name_and_shared_ones_count(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        from_ada = (await _create(client))["id"]
        assert (await _share(client, from_ada)).status_code == 200

        who[0] = grace
        own = (await _create(client))["id"]
        runbook = (await _create(client, "runbook"))["id"]
        assert (await _attach(client, grace_bot.id, own)).status_code == 201

        # Ada's and Grace's are both called `postmortem`: neither may quietly
        # replace the other on the agent.
        clash = await _attach(client, grace_bot.id, from_ada)
        assert _answer(clash) == (
            409,
            {"detail": "This agent already has a skill called 'postmortem'."},
        )

        detached = await client.delete(f"/gateway/agents/{grace_bot.id}/skills/{own}")
        assert detached.status_code == 204
        assert (await _attach(client, grace_bot.id, from_ada)).status_code == 201

        # Someone else's skill takes a place on the agent like any other.
        set_skill_limits(SkillLimits(max_skills_per_agent=1))
        try:
            full = await _attach(client, grace_bot.id, runbook)
        finally:
            set_skill_limits(SkillLimits())
        assert full.status_code == 422, full.text
        assert "at most 1 skills" in full.json()["detail"]


async def test_a_kept_copy_shows_on_its_agent_and_goes_no_further(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (await client.delete(f"/gateway/skills/{skill_id}")).status_code == 204

        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert kept["id"] != skill_id
        assert (kept["slug"], kept["owner_id"], kept["can_edit"]) == (
            "postmortem",
            grace.id,
            False,
        )
        assert kept["kept"]["kept_at"] is not None
        assert {**kept["kept"], "kept_at": None} == {
            "owner_name": "ada",
            "owner_in_workspace": True,
            "kept_at": None,
            "reason": "deleted",
        }

        # It is reached from the agent: the Library does not list it.
        assert (
            await client.get("/gateway/skills", params={"scope": "all"})
        ).json() == []
        opened = await client.get(f"/gateway/skills/{kept['id']}")
        assert opened.status_code == 200
        assert opened.json()["kept"] == kept["kept"]

        # It stays on the agent it was left on.
        elsewhere = await _attach(client, second_bot.id, kept["id"])
        assert elsewhere.status_code == 409
        assert "Duplicate it to your Library" in elsewhere.json()["detail"]
        again = await _share(client, kept["id"])
        assert again.status_code == 409
        assert "can't be shared" in again.json()["detail"]
