"""A controller that takes skills as pieces: its assignment names each agent's
skills by digest, and it downloads each piece by digest, only for an agent
placed on it and only while that agent is delivered it.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import replace
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, Tenant, TenantMember, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    attach_skill_to_agent,
    create_skill,
    detach_skill_from_agent,
    get_skill_store,
    list_agent_skills,
)
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, set_skill_limits
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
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


async def _device(
    harness: Harness,
    client: httpx.AsyncClient,
    owner: User,
    *,
    pieces: bool = True,
    tenant_id: str = TENANT_ZERO_ID,
) -> EnrolledController:
    controller = await enroll_console(
        harness, client, owner, tenant_id=tenant_id, device_id=uuid.uuid4().hex * 2
    )
    await ensure_connected(client, controller)
    report = status_report(1, providers=[provider("claude")])
    report["controller"]["features"].append("skills.isolated")
    if pieces:
        report["controller"]["features"].append("skills.pieces")
    status = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert status.status_code == 200, status.text
    return controller


async def _agent(
    client: httpx.AsyncClient,
    owner: User,
    controller: EnrolledController,
    name: str,
    **definition_overrides: Any,
) -> str:
    created = await create_managed_agent(
        client,
        owner,
        name=name,
        controller_id=controller.controller_id,
        definition_body=definition(**definition_overrides),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["agent_id"])


async def _attach(
    harness: Harness, owner: User, agent_id: str, slug: str, content: str
) -> str:
    async with harness.session_factory() as session:
        skill = await create_skill(
            SkillCreateRequest(slug=slug, content=content), owner, session, _STORE
        )
        await attach_skill_to_agent(
            agent_id, skill.id, owner, session, AgentStore(), _STORE
        )
        return skill.id


async def _definitions(
    client: httpx.AsyncClient, controller: EnrolledController
) -> dict[str, dict[str, Any]]:
    got = await client.get(
        f"/v1/management/controllers/{controller.controller_id}/assignment",
        headers=controller.headers,
    )
    assert got.status_code == 200, got.text
    return {entry["agent_id"]: entry["definition"] for entry in got.json()["agents"]}


def _digest(definition_: dict[str, Any], name: str) -> str:
    return next(
        s["digest"] for s in definition_["skill_index"]["skills"] if s["name"] == name
    )


async def _fetch(
    client: httpx.AsyncClient,
    controller: EnrolledController,
    agent_id: str,
    digest: str,
) -> httpx.Response:
    return await client.get(
        f"/v1/management/controllers/{controller.controller_id}"
        f"/agents/{agent_id}/skills/{digest}",
        headers=controller.headers,
    )


async def test_a_pieces_controller_gets_an_index_and_downloads_each_piece(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        controller = await _device(harness, client, ada)
        agent_id = await _agent(
            client,
            ada,
            controller,
            "ada-bot",
            skills=[{"name": "from-template", "content": "# Template\n"}],
        )
        await _attach(harness, ada, agent_id, "runbook", "# Runbook\n\nStep one.\n")

        [entry] = (await _definitions(client, controller)).values()
        # Names and digests only: no skill body travels in the assignment.
        assert "skills" not in entry
        index = entry["skill_index"]
        assert [s["name"] for s in index["skills"]] == ["from-template", "runbook"]
        assert index["own"] == [0, 1]

        for listed in index["skills"]:
            got = await _fetch(client, controller, agent_id, listed["digest"])
            assert got.status_code == 200, got.text
            body = got.json()
            files = {f["path"]: base64.b64decode(f["bytes"]) for f in body["files"]}
            assert body["name"] == listed["name"]
            assert body["digest"] == listed["digest"]
            assert sum(len(data) for data in files.values()) == listed["bytes"]
            assert "immutable" in got.headers["cache-control"]
        runbook = await _fetch(client, controller, agent_id, _digest(entry, "runbook"))
        [main] = [f for f in runbook.json()["files"] if f["path"] == "SKILL.md"]
        assert b"Step one." in base64.b64decode(main["bytes"])


async def test_an_older_controller_keeps_inline_skills_and_its_own_etag(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        old = await _device(harness, client, ada, pieces=False)
        agent_id = await _agent(client, ada, old, "old-bot")
        await _attach(harness, ada, agent_id, "runbook", "# Runbook\n")

        got = await client.get(
            f"/v1/management/controllers/{old.controller_id}/assignment",
            headers=old.headers,
        )
        [entry] = got.json()["agents"]
        assert "skill_index" not in entry["definition"]
        assert [s["name"] for s in entry["definition"]["skills"]] == ["runbook"]
        inline_etag = got.headers["etag"]

        # The same machine taking pieces from now on isn't told its saved
        # inline assignment is unchanged.
        report = status_report(2, providers=[provider("claude")])
        report["controller"]["features"] += ["skills.isolated", "skills.pieces"]
        status = await client.put(
            f"/v1/management/controllers/{old.controller_id}/status",
            json=report,
            headers=old.headers,
        )
        assert status.status_code == 200, status.text
        again = await client.get(
            f"/v1/management/controllers/{old.controller_id}/assignment",
            headers={**old.headers, "If-None-Match": inline_etag},
        )
        assert again.status_code == 200, again.text
        assert "skill_index" in again.json()["agents"][0]["definition"]


async def test_a_piece_is_served_only_through_an_agent_placed_here_that_has_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        here = await _device(harness, client, ada)
        elsewhere = await _device(harness, client, ada)
        mine = await _agent(client, ada, here, "mine")
        sibling = await _agent(client, ada, here, "sibling")
        far = await _agent(client, ada, elsewhere, "far")
        skill_id = await _attach(harness, ada, mine, "runbook", "# Runbook\n")
        await _attach(harness, ada, sibling, "other", "# Other\n")
        await _attach(harness, ada, far, "distant", "# Distant\n")

        index_here = await _definitions(client, here)
        runbook = _digest(index_here[mine], "runbook")
        other = _digest(index_here[sibling], "other")
        distant = _digest((await _definitions(client, elsewhere))[far], "distant")

        assert (await _fetch(client, here, mine, runbook)).status_code == 200
        # Another agent's piece, asked through the wrong agent.
        assert (await _fetch(client, here, mine, other)).status_code == 404
        # An agent placed on another controller, by its own digest.
        assert (await _fetch(client, here, far, distant)).status_code == 404
        # Not a digest at all.
        assert (await _fetch(client, here, mine, "x" * 64)).status_code == 422

        # Once detached, the piece is no longer delivered, so not served.
        async with harness.session_factory() as session:
            await detach_skill_from_agent(mine, skill_id, ada, session, _STORE)
        assert (await _fetch(client, here, mine, runbook)).status_code == 404


async def test_a_controller_in_another_workspace_gets_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    other = f"tenant-{uuid.uuid4().hex[:8]}"
    async with harness.session_factory() as session:
        session.add(
            Tenant(id=other, slug=other, name="Lab", organization_id=TENANT_ZERO_ID)
        )
        session.add(TenantMember(tenant_id=other, user_id=ada.id, role="member"))
        await session.commit()
    async with harness.client() as client:
        home = await _device(harness, client, ada)
        agent_id = await _agent(client, ada, home, "home-bot")
        await _attach(harness, ada, agent_id, "runbook", "# Runbook\n")
        digest = _digest((await _definitions(client, home))[agent_id], "runbook")
        lab = await _device(harness, client, ada, tenant_id=other)

        assert (await _fetch(client, lab, agent_id, digest)).status_code == 404


async def test_a_piece_whose_stored_files_went_missing_is_asked_again_later(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mem = InMemoryObjectClient()

    def _blob_store() -> DefaultSkillBlobStore:
        # A fresh cache each time, so a read goes to the objects.
        return DefaultSkillBlobStore(
            write_mode="s3",
            object_client=mem,
            key_prefix="pieces",
            cache_max_bytes=1024 * 1024,
        )

    set_skill_blob_store(_blob_store())
    try:
        harness = build_harness(session_factory, skills=True)
        ada = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await _device(harness, client, ada)
            agent_id = await _agent(client, ada, controller, "s3-bot")
            async with harness.session_factory() as session:
                skill = await create_skill(
                    SkillCreateRequest(slug="runbook", content="# Gone soon\n"),
                    ada,
                    session,
                    get_skill_store(),
                )
                await attach_skill_to_agent(
                    agent_id, skill.id, ada, session, AgentStore(), get_skill_store()
                )
            digest = _digest(
                (await _definitions(client, controller))[agent_id], "runbook"
            )

            set_skill_blob_store(_blob_store())
            key = next(k for k, (v, _) in mem.objects.items() if b"Gone soon" in v)
            mem.objects.pop(key)
            got = await _fetch(client, controller, agent_id, digest)
            # The assignment still names it, by a digest no piece has: the
            # controller keeps the version it has and says the skill failed,
            # rather than publishing the agent without it.
            index = (await _definitions(client, controller))[agent_id]["skill_index"]
            [entry] = [s for s in index["skills"] if s["name"] == "runbook"]
            # Asked for, it is a retryable 503, like the files themselves.
            stand_in = await _fetch(client, controller, agent_id, entry["digest"])
        # Not "no such skill": the controller keeps it and asks again.
        assert got.status_code == 503, got.text
        assert got.json()["error"]["retryable"] is True
        assert entry["digest"] != digest
        assert index["own"] == [0]
        assert stand_in.status_code == 503, stand_in.text
        assert stand_in.json()["error"]["retryable"] is True
    finally:
        reset_skill_blob_store()


async def test_an_unreadable_skill_keeps_its_place_under_the_skill_limit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """More skills attached than the limit allows (it was lowered since), and
    one inside the limit unreadable: it keeps its place, so the index, the
    pieces served and the Skills list all leave out the same one."""
    mem = InMemoryObjectClient()

    def _blob_store() -> DefaultSkillBlobStore:
        return DefaultSkillBlobStore(
            write_mode="s3",
            object_client=mem,
            key_prefix="limit",
            cache_max_bytes=1024 * 1024,
        )

    set_skill_blob_store(_blob_store())
    try:
        harness = build_harness(session_factory, skills=True)
        ada = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await _device(harness, client, ada)
            agent_id = await _agent(client, ada, controller, "capped-bot")
            for slug in ("alpha", "bravo", "charlie"):
                await _attach(harness, ada, agent_id, slug, f"# {slug} body\n")
            whole = (await _definitions(client, controller))[agent_id]["skill_index"]
            charlie = _digest({"skill_index": whole}, "charlie")
            set_skill_limits(replace(DEFAULT_SKILL_LIMITS, max_skills_per_agent=2))
            set_skill_blob_store(_blob_store())
            key = next(k for k, (v, _) in mem.objects.items() if b"alpha body" in v)
            mem.objects.pop(key)
            index = (await _definitions(client, controller))[agent_id]["skill_index"]
            served = await _fetch(client, controller, agent_id, charlie)
            async with harness.session_factory() as session:
                listed = await list_agent_skills(
                    agent_id, ada, session, get_skill_store()
                )
        assert sorted(s["name"] for s in index["skills"]) == ["alpha", "bravo"]
        assert len(index["own"]) == 2
        # Left out by the limit: not served either (asked again later, as
        # anything is while one of the agent's skills can't be read).
        assert served.status_code == 503, served.text
        statuses = {s.slug: s.status for s in listed}
        assert statuses["charlie"] == "over_count"
        assert statuses["bravo"] != "over_count"
        assert statuses["alpha"] != "over_count"
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)
        reset_skill_blob_store()
