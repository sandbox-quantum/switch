"""`compactAtTokens` reaches only controllers that take it.

A controller older than the setting (#2779) refuses an advanced key it does
not know and marks the agent's definition invalid, so its assignment leaves
the key out, the room settings' included. One that reports no version, or one
that can't be compared, is treated as older.

Through the real controller routes, against Postgres.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.db.models import TENANT_ZERO_ID, AgentController
from switch_core.management.room_settings import RoomAgentSettings
from switch_core.management.schemas import (
    COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION,
    takes_compact_at_tokens,
)
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    bearer,
    build_harness,
    enroll_console,
)
from tests.switch_core.management.test_agent_operations import (
    _agent_with_key,
    _assigned,
    _call,
    _create_body,
    _online,
)
from tests.switch_core.management.test_room_settings import _room_with, _set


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


async def _reports_version(
    harness: Harness, controller: EnrolledController, version: str | None
) -> None:
    async with harness.session_factory() as session:
        await session.execute(
            update(AgentController)
            .where(AgentController.id == controller.controller_id)
            .values(version=version)
        )
        await session.commit()


async def _definition_on(
    harness: Harness, client: httpx.AsyncClient, version: str | None
) -> dict:
    """The definition a controller reporting `version` is assigned for an
    agent with `compactAtTokens` set, in its definition and in one room."""
    owner = await add_member(harness.session_factory, "ada")
    controller = await enroll_console(harness, client, owner, name="laptop")
    await _online(client, controller)
    helper_id, key = await _agent_with_key(
        harness, owner, "helper", can_manage_agents=True
    )
    response = await _call(
        client,
        helper_id,
        "create_agent",
        bearer(key),
        _create_body(
            "laptop", advanced_config={"compactAtTokens": 150000, "effort": "high"}
        ),
    )
    assert response.status_code == 200, response.text
    agent_id = response.json()["result"]["agent_id"]
    room_id = await _room_with(harness, owner, agent_id, "security")
    await _set(
        harness,
        agent_id,
        room_id,
        RoomAgentSettings(advanced_config={"compactAtTokens": 90000}),
    )
    await _reports_version(harness, controller, version)
    definition = (await _assigned(client, controller))[agent_id]["definition"]
    definition["room_id"] = room_id
    return definition


class TestTheAssignment:
    async def test_an_older_controller_is_not_sent_it(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        definition = await _definition_on(harness, client, "0.33.4")

        assert definition["advanced_config"] == {"effort": "high"}
        assert definition["room_settings"] == {
            definition["room_id"]: {"advanced_config": {}}
        }

    async def test_a_controller_that_takes_it_is_sent_it_unchanged(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        definition = await _definition_on(harness, client, "0.33.5-dev.1036.g1aad618")

        assert definition["advanced_config"] == {
            "compactAtTokens": 150000,
            "effort": "high",
        }
        assert definition["room_settings"] == {
            definition["room_id"]: {"advanced_config": {"compactAtTokens": 90000}}
        }

    async def test_a_controller_with_no_version_is_not_sent_it(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        definition = await _definition_on(harness, client, None)

        assert definition["advanced_config"] == {"effort": "high"}
        assert definition["room_settings"] == {
            definition["room_id"]: {"advanced_config": {}}
        }


@pytest.mark.parametrize(
    ("version", "takes"),
    [
        (COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION, True),
        ("0.33.5-dev.1036.g1aad618", True),
        ("0.33.5-dev.1043.gf1dacb1", True),
        ("0.33.5", True),
        ("0.34.0", True),
        ("0.33.5-dev.1034.gbcb9ed4", False),
        ("0.33.4", False),
        # Built from source without a release's version, as Console and the
        # agent box package it: no way to tell it has the setting.
        ("0.1.1", False),
        (None, False),
        ("not-a-version", False),
    ],
)
def test_which_versions_take_it(version: str | None, takes: bool) -> None:
    controller = AgentController(
        tenant_id=TENANT_ZERO_ID, name="laptop", kind="console", version=version
    )
    assert takes_compact_at_tokens(controller) is takes


class TestTheAssignmentETag:
    async def test_an_upgraded_controller_is_sent_the_setting_not_304(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        # The assignment's revision does not move when a controller upgrades,
        # so the ETag must: a controller that saved the stripped assignment
        # gets it again in full once it takes `compactAtTokens`.
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        response = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", advanced_config={"compactAtTokens": 150000}),
        )
        assert response.status_code == 200, response.text
        agent_id = response.json()["result"]["agent_id"]
        path = f"/v1/management/controllers/{controller.controller_id}/assignment"

        await _reports_version(harness, controller, "0.33.4")
        old = await client.get(path, headers=controller.headers)
        assert old.status_code == 200, old.text
        old_entry = {e["agent_id"]: e for e in old.json()["agents"]}[agent_id]
        assert "compactAtTokens" not in old_entry["definition"]["advanced_config"]
        unchanged = await client.get(
            path, headers={**controller.headers, "If-None-Match": old.headers["ETag"]}
        )
        assert unchanged.status_code == 304

        await _reports_version(harness, controller, "0.33.5-dev.1036.g1aad618")
        new = await client.get(
            path, headers={**controller.headers, "If-None-Match": old.headers["ETag"]}
        )

        assert new.status_code == 200, new.text
        assert new.json()["revision"] == old.json()["revision"]
        assert new.headers["ETag"] != old.headers["ETag"]
        new_entry = {e["agent_id"]: e for e in new.json()["agents"]}[agent_id]
        assert new_entry["definition"]["advanced_config"]["compactAtTokens"] == 150000
