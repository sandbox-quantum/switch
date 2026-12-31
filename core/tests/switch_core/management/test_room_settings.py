"""A managed agent's own settings in one room, as agent management keeps them.

They live on the agent's membership of the room, are checked against its
provider, and reach the machine that runs it with its assignment, under a new
revision so the machine reads it again. Settings that widen what the agent may
do are refused for a single room.

Through the real controller routes, against Postgres.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.db.models import TENANT_ZERO_ID, Room, User, room_agents
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.schemas import AgentModelSummary
from switch_core.management.errors import ManagementError
from switch_core.management.room_settings import (
    RoomAgentSettings,
    describe,
    merged_direct_settings,
    merged_settings,
)
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    enroll_console,
)
from tests.switch_core.management.test_agent_operations import (
    _agent_with_key,
    _assigned,
    _created,
    _online,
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


async def _room_with(harness: Harness, owner: User, agent_id: str, name: str) -> str:
    async with harness.session_factory() as session:
        room = Room(
            transport_room_id=f"!{name}:test",
            name=name,
            description="",
            owner_id=owner.id,
            read_visibility="private",
            write_visibility="private",
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=agent_id)
        )
        await session.commit()
        return room.id


async def _set(
    harness: Harness, agent_id: str, room_id: str, settings: RoomAgentSettings
) -> dict | None:
    async with harness.session_factory() as session:
        return await harness.management.service.set_room_settings(
            session, TENANT_ZERO_ID, agent_id, room_id, settings
        )


async def _stored(harness: Harness, agent_id: str, room_id: str) -> dict | None:
    async with harness.session_factory() as session:
        return (
            await session.execute(
                select(room_agents.c.settings).where(
                    room_agents.c.room_id == room_id,
                    room_agents.c.agent_id == agent_id,
                )
            )
        ).scalar_one()


async def _controller_revision(harness: Harness, controller_id: str) -> int:
    async with harness.session_factory() as session:
        controller = await harness.management.service.controllers.get(
            session, TENANT_ZERO_ID, controller_id
        )
        assert controller is not None
        return controller.assignment_revision


class TestTheMachineGetsARoomsSettings:
    async def test_settings_reach_the_assignment_under_a_new_revision(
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
        other_id = await _room_with(harness, owner, agent_id, "chat")
        before = await _assigned(client, controller)
        assert "room_settings" not in before[agent_id]["definition"]
        revision_before = await _controller_revision(harness, controller.controller_id)

        stored = await _set(
            harness,
            agent_id,
            room_id,
            RoomAgentSettings(
                model="opus",
                advanced_config={"effort": "high"},
                instructions="Review carefully.",
            ),
        )

        assert stored == {
            "model": "opus",
            "advanced_config": {"effort": "high"},
            "instructions": "Review carefully.",
        }
        entry = (await _assigned(client, controller))[agent_id]
        assert entry["definition"]["room_settings"] == {room_id: stored}
        assert other_id not in entry["definition"]["room_settings"]
        async with harness.session_factory() as session:
            rooms = RoomStore()
            assert await rooms.agent_settings_in_room(session, room_id) == {
                agent_id: stored
            }
            assert await rooms.agent_settings_in_room(session, other_id) == {}
        assert entry["revision"] > before[agent_id]["revision"]
        assert (
            await _controller_revision(harness, controller.controller_id)
            > revision_before
        )

    async def test_empty_settings_clear_the_room_back_to_the_agents_own(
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

        assert await _set(harness, agent_id, room_id, RoomAgentSettings()) is None

        assert await _stored(harness, agent_id, room_id) is None
        entry = (await _assigned(client, controller))[agent_id]
        assert "room_settings" not in entry["definition"]

    async def test_setting_the_same_settings_again_is_no_new_revision(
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
        revision = await _controller_revision(harness, controller.controller_id)

        await _set(harness, agent_id, room_id, RoomAgentSettings(model="opus"))

        assert await _controller_revision(harness, controller.controller_id) == revision


class TestWhatIsRefused:
    async def test_a_setting_the_provider_does_not_take(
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

        with pytest.raises(ManagementError) as refused:
            await _set(
                harness,
                agent_id,
                room_id,
                RoomAgentSettings(advanced_config={"verbosity": "low"}),
            )

        assert refused.value.status_code == 422
        assert "verbosity" in refused.value.message
        assert await _stored(harness, agent_id, room_id) is None

    async def test_an_agent_switch_does_not_run(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        agent_id, _ = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )
        room_id = await _room_with(harness, owner, agent_id, "security")

        with pytest.raises(ManagementError) as refused:
            await _set(harness, agent_id, room_id, RoomAgentSettings(model="opus"))

        assert refused.value.status_code == 409

    async def test_a_room_the_agent_is_not_in(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        agent_id = await _created(client, helper_id, key, "laptop")
        room_id = await _room_with(harness, owner, helper_id, "elsewhere")

        with pytest.raises(ManagementError) as refused:
            await _set(harness, agent_id, room_id, RoomAgentSettings(model="opus"))

        assert refused.value.status_code == 404


class TestTheSettingsModel:
    @pytest.mark.parametrize(
        "key", ["permissionMode", "tools", "disallowedTools", "isolation", "webSearch"]
    )
    def test_settings_that_widen_what_the_agent_may_do_are_refused(
        self, key: str
    ) -> None:
        with pytest.raises(ValueError, match=key):
            RoomAgentSettings(advanced_config={key: "x"})

    def test_blank_fields_are_unset(self) -> None:
        settings = RoomAgentSettings(provider="  ", model="  ", instructions="")
        assert settings.is_empty()
        assert settings.stored() is None

    def test_a_change_is_merged_over_what_the_room_has(self) -> None:
        merged = merged_settings(
            {"model": "opus", "advanced_config": {"effort": "high"}},
            RoomAgentSettings(advanced_config={"maxTurns": 5}),
        )
        assert merged.model == "opus"
        assert merged.advanced_config == {"effort": "high", "maxTurns": 5}

    def test_describe_says_what_the_room_runs_with(self) -> None:
        assert describe(None) == "its own settings (nothing changed for this room)"
        assert (
            describe({"model": "opus", "advanced_config": {"effort": "high"}})
            == "model opus, effort high"
        )
        assert (
            describe({"provider": "gemini", "model": "gemini-4-neon"})
            == "provider gemini, model gemini-4-neon"
        )

    def test_managed_agent_refuses_per_room_provider(self) -> None:
        with pytest.raises(ValueError, match="provider cannot be set for one room"):
            RoomAgentSettings(provider="codex").check_for("claude_code")

    def test_direct_agent_validates_provider_and_model_against_catalog(self) -> None:
        catalog = [
            AgentModelSummary(
                name="gemini-4-hydrogen",
                description="Default",
                provider="gemini",
                display_name="Gemini 4 Hydrogen",
            ),
            AgentModelSummary(
                name="gemini-4-neon",
                description="Fast",
                provider="gemini",
                display_name="Gemini 4 Neon",
            ),
            AgentModelSummary(
                name="gpt-5",
                description="OpenAI",
                provider="openai",
                display_name="GPT-5",
            ),
        ]
        # Valid combinations pass
        RoomAgentSettings().check_for_direct_models(catalog)
        RoomAgentSettings(provider="gemini").check_for_direct_models(catalog)
        RoomAgentSettings(model="gemini-4-neon").check_for_direct_models(catalog)
        RoomAgentSettings(
            provider="gemini", model="gemini-4-neon", instructions="Be brief."
        ).check_for_direct_models(catalog)
        RoomAgentSettings(provider="openai", model="gpt-5").check_for_direct_models(
            catalog
        )

        # Invalid combinations fail clearly
        with pytest.raises(ValueError, match="advanced settings"):
            RoomAgentSettings(
                advanced_config={"effort": "high"}
            ).check_for_direct_models(catalog)
        with pytest.raises(ValueError, match="provider 'anthropic'"):
            RoomAgentSettings(provider="anthropic").check_for_direct_models(catalog)
        with pytest.raises(ValueError, match="model 'unknown'"):
            RoomAgentSettings(model="unknown").check_for_direct_models(catalog)
        with pytest.raises(ValueError, match="not available for provider 'openai'"):
            RoomAgentSettings(
                provider="openai", model="gemini-4-neon"
            ).check_for_direct_models(catalog)

        # Catalog without providers rejects setting provider
        no_provider_catalog = [AgentModelSummary(name="m1", description="M1")]
        RoomAgentSettings(model="m1").check_for_direct_models(no_provider_catalog)
        with pytest.raises(ValueError, match="selectable providers"):
            RoomAgentSettings(provider="gemini").check_for_direct_models(
                no_provider_catalog
            )

    def test_merged_direct_settings_clears_incompatible_model_on_provider_switch(
        self,
    ) -> None:
        catalog = [
            AgentModelSummary(name="gemini-4-neon", description="", provider="gemini"),
            AgentModelSummary(name="gpt-5", description="", provider="openai"),
        ]
        switched = merged_direct_settings(
            {"provider": "gemini", "model": "gemini-4-neon", "instructions": "Hi"},
            RoomAgentSettings(provider="openai"),
            catalog,
        )
        assert switched.provider == "openai"
        assert switched.model is None
        assert switched.instructions == "Hi"

        kept = merged_direct_settings(
            {"provider": "gemini", "model": "gemini-4-neon"},
            RoomAgentSettings(provider="gemini"),
            catalog,
        )
        assert kept.provider == "gemini"
        assert kept.model == "gemini-4-neon"
