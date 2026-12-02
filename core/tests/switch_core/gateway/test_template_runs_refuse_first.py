"""A template run from Switch Console refuses what the rooms would refuse
before it creates any agent: a package the runner cannot read, and a group
template run by someone who is not a workspace admin."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_management import (
    CheckedPlacement,
    NewManagedAgent,
)
from switch_core.db.models import Room, RoomGroup
from switch_core.gateway import rooms as gateway_rooms
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.role_matrix.harness import (
    TENANT,
    Persona,
    build_gateway,
    client,
    seed_people,
)


class RecordingManagement:
    """Takes every placement, and records any agent a run tries to create."""

    def __init__(self) -> None:
        self.created: list[str] = []

    async def list_machines(self, tenant_id: str, owner_id: str) -> list[dict]:
        return []

    async def check_new_agent(
        self, tenant_id: str, owner_id: str, spec: NewManagedAgent
    ) -> CheckedPlacement:
        return CheckedPlacement(
            machine_id="m-laptop", machine_name="laptop", workspaces_dir="/w"
        )

    async def create_agent(
        self, tenant_id: str, owner_id: str, spec: NewManagedAgent, protocol: Any
    ) -> dict[str, Any]:
        self.created.append(spec.name)
        raise AssertionError(f"a refused run created agent {spec.name}")


def _agent(name: str) -> dict[str, Any]:
    return {
        "slot": name,
        "name": name,
        "description": "d",
        "display_name": None,
        "instructions": "Help.",
        "provider": "claude",
        "machine": "laptop",
        "model": None,
        "advanced_config": {},
        "isolation": "shared",
        "auto_approve": False,
        "directory": None,
        "addressing": "owner-agents",
        "connections": [],
    }


ROOM_WITH_PACKAGE = """\
room:
  name: queue room
  description: d
  agents: [queue-worker]
  packages: [{name: queue-package}]
"""

GROUP = """\
group:
  name: queue group
rooms:
  - name: queue room
    description: d
    agents: [queue-worker]
"""


@pytest.mark.parametrize(
    ("document", "status", "says"),
    [
        (
            ROOM_WITH_PACKAGE,
            400,
            "No package named 'queue-package' is accessible to you",
        ),
        (GROUP, 403, "Only workspace admins can deploy group templates"),
    ],
)
async def test_a_refused_run_creates_no_agent(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    document: str,
    status: int,
    says: str,
) -> None:
    management = RecordingManagement()
    monkeypatch.setattr(gateway_rooms, "management_port", lambda: management)
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        response = await http.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [_agent("queue-worker")],
                "yaml": document,
                "template_name": "queue",
            },
            headers=people.headers(Persona.MEMBER),
        )

    assert response.status_code == status, response.text
    assert says in response.json()["detail"]
    assert management.created == []
    with tenant_scope(TENANT):
        async with session_factory() as session:
            assert (await session.execute(select(Room))).scalars().all() == []
            assert (await session.execute(select(RoomGroup))).scalars().all() == []


@pytest.mark.parametrize(
    ("document", "status", "says"),
    [
        (
            ROOM_WITH_PACKAGE.replace("  agents: [queue-worker]\n", ""),
            400,
            "Ask its owner to share it with you",
        ),
        (
            GROUP.replace("    agents: [queue-worker]\n", "")
            + "  - name: second room\n    description: d\n"
            "    packages: [{name: queue-package}]\n",
            403,
            "Only workspace admins can deploy group templates",
        ),
    ],
)
async def test_from_yaml_refuses_before_making_a_group_or_room(
    session_factory: async_sessionmaker[AsyncSession],
    document: str,
    status: int,
    says: str,
) -> None:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        response = await http.post(
            "/gateway/rooms/from-yaml",
            json={"yaml": document, "template_name": "queue"},
            headers=people.headers(Persona.MEMBER),
        )

    assert response.status_code == status, response.text
    assert says in response.json()["detail"]
    with tenant_scope(TENANT):
        async with session_factory() as session:
            assert (await session.execute(select(Room))).scalars().all() == []
            assert (await session.execute(select(RoomGroup))).scalars().all() == []


async def test_an_admin_group_run_with_an_unreadable_package_makes_no_group(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    document = GROUP.replace("    agents: [queue-worker]\n", "") + (
        "    packages: [{name: queue-package}]\n"
    )
    async with client(gateway) as http:
        response = await http.post(
            "/gateway/rooms/from-yaml",
            json={"yaml": document, "template_name": "queue"},
            headers=people.headers(Persona.WORKSPACE_ADMIN),
        )

    assert response.status_code == 400, response.text
    assert "No package named 'queue-package'" in response.json()["detail"]
    with tenant_scope(TENANT):
        async with session_factory() as session:
            assert (await session.execute(select(RoomGroup))).scalars().all() == []
