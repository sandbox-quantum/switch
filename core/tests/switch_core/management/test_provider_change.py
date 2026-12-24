"""Changing the provider a managed agent runs.

The machine must have the new provider installed and signed in, as for a
move; what belonged to the old provider (its model, its advanced settings,
the same in each room) does not carry over; and an agent asking through
`update_agent_detail` gets the new provider's defaults for whatever it does
not set.

Through the real gateway, controller and agent routes, against Postgres.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.db.models import User
from switch_core.management.room_settings import RoomAgentSettings
from switch_core.providers.registry import new_agent_auto_mode
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    build_harness,
    cookies_for,
    enroll_console,
    provider,
)
from tests.switch_core.management.test_agent_operations import (
    OwnersDesk,
    _agent_with_key,
    _assigned,
    _call,
    _created,
    _online,
    desk,  # noqa: F401  (fixture)
)
from tests.switch_core.management.test_room_settings import (
    _room_with,
    _set,
    _stored,
)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _patch(
    client: httpx.AsyncClient, owner: User, agent_id: str, definition: dict[str, Any]
) -> httpx.Response:
    return await client.patch(
        f"/gateway/management/agents/{agent_id}",
        json={"definition": definition},
        cookies=cookies_for(owner),
    )


async def _definition(
    client: httpx.AsyncClient, owner: User, agent_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
    )
    assert response.status_code == 200, response.text
    return response.json()["definition"]


class TestTheMachineMustRunTheNewProvider:
    @pytest.mark.parametrize(
        ("codex", "code"),
        [
            (None, "provider_not_installed"),
            (provider("codex", installed=False), "provider_not_installed"),
            (provider("codex", auth="missing"), "provider_login_missing"),
            (provider("codex", auth="expired"), "provider_login_expired"),
        ],
    )
    async def test_a_provider_the_machine_cannot_run_is_refused(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        codex: dict[str, Any] | None,
        code: str,
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client,
            controller,
            providers=[provider("claude"), *([codex] if codex else [])],
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        before = await _definition(client, owner, agent_id)

        response = await _patch(
            client, owner, agent_id, {**before, "provider": "codex"}
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == code
        assert (await _definition(client, owner, agent_id))["provider"] == "claude"

    async def test_a_provider_the_machine_runs_is_taken(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude"), provider("codex")]
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        before = await _definition(client, owner, agent_id)
        revision = (await _assigned(client, controller))[agent_id]["revision"]

        response = await _patch(
            client,
            owner,
            agent_id,
            {**before, "provider": "codex", "model": None, "advanced_config": {}},
        )

        assert response.status_code == 200, response.text
        entry = (await _assigned(client, controller))[agent_id]
        assert entry["definition"]["provider"] == "codex"
        assert entry["definition"]["directory"] == before["directory"]
        assert entry["revision"] > revision


class TestTheOldProvidersSettingsGo:
    async def test_each_rooms_model_and_advanced_settings_are_cleared(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude"), provider("codex")]
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        reviewing = await _room_with(harness, owner, agent_id, "security")
        tuned = await _room_with(harness, owner, agent_id, "chat")
        await _set(
            harness,
            agent_id,
            reviewing,
            RoomAgentSettings(
                model="opus",
                advanced_config={"effort": "high"},
                instructions="Review carefully.",
            ),
        )
        await _set(harness, agent_id, tuned, RoomAgentSettings(model="opus"))
        before = await _definition(client, owner, agent_id)

        response = await _patch(
            client,
            owner,
            agent_id,
            {**before, "provider": "codex", "model": None, "advanced_config": {}},
        )

        assert response.status_code == 200, response.text
        assert await _stored(harness, agent_id, reviewing) == {
            "instructions": "Review carefully."
        }
        assert await _stored(harness, agent_id, tuned) is None
        entry = (await _assigned(client, controller))[agent_id]
        assert entry["definition"]["room_settings"] == {
            reviewing: {"instructions": "Review carefully."}
        }

    async def test_a_change_that_keeps_the_provider_keeps_them(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        room_id = await _room_with(harness, owner, agent_id, "security")
        await _set(harness, agent_id, room_id, RoomAgentSettings(model="opus"))
        before = await _definition(client, owner, agent_id)

        response = await _patch(
            client, owner, agent_id, {**before, "instructions": "Be brief."}
        )

        assert response.status_code == 200, response.text
        assert await _stored(harness, agent_id, room_id) == {"model": "opus"}


class TestAnAgentAskingForIt:
    async def test_what_it_does_not_set_takes_the_new_providers_default(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,  # noqa: F811
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude"), provider("codex")]
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        tuned = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": agent_id,
                "model": "opus",
                "advanced_config": {"effort": "high"},
                "auto_mode": False,
            },
        )
        assert tuned.status_code == 200, tuned.text

        asked = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": agent_id, "provider": "codex"},
        )
        assert asked.status_code == 200, asked.text
        assert "awaiting_confirmation" in asked.json()["result"]
        reply = await desk.send(await desk.in_person(owner), "@builder confirm")

        assert reply.startswith("Changed `builder`"), reply
        definition = (await _assigned(client, controller))[agent_id]["definition"]
        assert definition["provider"] == "codex"
        assert definition["model"] is None
        assert definition["advanced_config"] == {}
        assert definition["auto_mode"] is new_agent_auto_mode("codex")

    async def test_what_it_sets_is_kept(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude"), provider("codex")]
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")

        refused = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": agent_id,
                "provider": "codex",
                "advanced_config": {"maxTurns": 10},
            },
        )

        assert refused.status_code == 400, refused.text
        assert "codex has no setting 'maxTurns'" in refused.json()["detail"]
