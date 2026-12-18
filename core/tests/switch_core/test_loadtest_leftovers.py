"""`loadtest/leftovers.py` against a real database: what a load run left in
the tables once its cleanup was done.

The script runs inside a switch-core pod on a deployed environment. Here it is
loaded from its file and pointed at the test database, since what matters is
that its counts read the schema as it is.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from switch_core.db.models import Client, Room
from switch_core.tenant_context import current_tenant_id

from .db.stores.test_agent_store import _make_agent

_SCRIPT = Path(__file__).parents[3] / "loadtest" / "leftovers.py"
_RUN = "load-20261215t010000-"


def _leftovers():
    spec = importlib.util.spec_from_file_location("loadtest_leftovers", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_it_counts_a_runs_rows_and_every_agent_client_with_no_agent(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = current_tenant_id()
    assert tenant is not None
    async with session_factory() as session:
        # Two agents of the run, each with its client and its key, and one of
        # another run that must not be counted under this run's name.
        await _make_agent(session, f"{_RUN}agent-1")
        await _make_agent(session, f"{_RUN}agent-2")
        await _make_agent(session, "load-20261214t010000-agent-1")
        # A client whose agent is gone: what a half-finished deletion leaves.
        session.add(
            Client(
                transport_user_id=f"@orphan-{uuid.uuid4().hex[:8]}:test",
                display_name="no agent behind it",
                type="agent",
            )
        )
        session.add_all(
            [
                Room(
                    transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
                    name=f"{_RUN}room-{n}",
                    description="",
                    archived_at=archived,
                )
                for n, archived in enumerate(
                    [None, datetime.now(UTC), datetime.now(UTC)]
                )
            ]
        )
        await session.commit()

    engine: AsyncEngine = session_factory.kw["bind"]
    url = engine.url
    for name, value in {
        "DB_HOST": url.host,
        "DB_PORT": str(url.port),
        "DB_USER": url.username,
        "DB_PASSWORD": url.password,
        "DB_NAME": url.database,
    }.items():
        monkeypatch.setenv(name, value or "")

    rows = await _leftovers().count(tenant, _RUN)

    assert rows == {
        "agents": 2,
        "agent_clients_without_an_agent": 1,
        "api_keys": 2,
        "rooms_active": 1,
        "rooms_archived": 2,
    }
