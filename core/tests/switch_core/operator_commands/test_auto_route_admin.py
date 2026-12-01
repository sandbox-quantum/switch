"""`switch-auto-route`, run as the operator runs it: from its argument parser
through `_run`, against this test's database as the restricted role a
deployment connects as. What it prints, what it stores, what it records in
the server's audit log and what it tells the running servers."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import auto_route_admin
from switch_core.auto_route_admin import set_switch
from switch_core.db.models import ServerAuditEvent
from switch_core.db.stores.server_settings_store import ServerSettingsStore
from switch_core.decision.gate import AUTO_ROUTE_CHANGED_SIGNAL
from tests.conftest import RLSHarness
from tests.switch_core.operator_commands.helpers import command_config
from tests.switch_core.operator_commands.test_entry_points import _environment

pytestmark = pytest.mark.no_ambient_tenant


async def _command(rls_harness: RLSHarness, *argv: str) -> int:
    return await auto_route_admin._run(
        command_config(rls_harness), auto_route_admin._parser().parse_args(argv)
    )


def _printed(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    return json.loads(capsys.readouterr().out)


async def _audit(rls_harness: RLSHarness) -> list[ServerAuditEvent]:
    async with rls_harness.owner() as session:
        return list(
            await session.scalars(
                select(ServerAuditEvent).order_by(ServerAuditEvent.occurred_at)
            )
        )


class _Bus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    def publish(self, kind: str, **fields: Any) -> None:
        self.published.append((kind, fields))


async def test_status_before_anyone_set_it_is_on(
    rls_harness: RLSHarness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _command(rls_harness, "status") == 0

    assert _printed(capsys) == {"auto_route": "on", "reason": None, "updated_at": None}
    assert await _audit(rls_harness) == []


async def test_off_stores_it_audits_it_and_status_shows_it(
    rls_harness: RLSHarness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _command(rls_harness, "off", "--reason", "provider incident") == 0
    done = _printed(capsys)
    assert await _command(rls_harness, "status") == 0
    status = _printed(capsys)

    assert done["auto_route"] == "off" and done["changed"] is True
    assert done["reason"] == "provider incident"
    assert status["auto_route"] == "off"
    assert status["reason"] == "provider incident"
    assert status["updated_at"] is not None
    [event] = await _audit(rls_harness)
    assert event.action == "auto_route.turned_off"
    assert event.actor_user_id is None
    assert event.target_type == "server_setting"
    assert event.target_id == "auto_route_disabled"
    assert event.details == {
        "reason": "provider incident",
        "was": "on",
        "platform_operator_command": True,
    }


async def test_on_turns_it_back_and_is_audited_too(
    rls_harness: RLSHarness, capsys: pytest.CaptureFixture[str]
) -> None:
    await _command(rls_harness, "off")
    capsys.readouterr()

    assert await _command(rls_harness, "on", "--reason", "resolved") == 0

    assert _printed(capsys)["auto_route"] == "on"
    actions = [(e.action, e.details["was"]) for e in await _audit(rls_harness)]  # type: ignore[index]
    assert actions == [("auto_route.turned_off", "on"), ("auto_route.turned_on", "off")]
    async with rls_harness.owner() as session:
        assert not (await ServerSettingsStore().auto_route(session)).disabled


async def test_off_twice_says_nothing_changed_and_keeps_the_new_reason(
    rls_harness: RLSHarness, capsys: pytest.CaptureFixture[str]
) -> None:
    await _command(rls_harness, "off", "--reason", "first")
    capsys.readouterr()

    await _command(rls_harness, "off", "--reason", "second")

    done = _printed(capsys)
    assert done["changed"] is False and done["reason"] == "second"
    assert len(await _audit(rls_harness)) == 2


async def test_each_change_tells_the_running_servers(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bus = _Bus()

    await set_switch(session_factory, bus, disabled=True, reason=None)  # type: ignore[arg-type]
    await set_switch(session_factory, bus, disabled=False, reason=None)  # type: ignore[arg-type]

    assert bus.published == [(AUTO_ROUTE_CHANGED_SIGNAL, {})] * 2


def test_the_reason_is_only_for_a_change() -> None:
    parser = auto_route_admin._parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["status", "--reason", "why"])
    with pytest.raises(SystemExit):
        parser.parse_args([])


async def test_main_in_a_process_of_its_own(rls_harness: RLSHarness) -> None:
    """`switch-auto-route` itself: the configuration read from the
    environment where switch-core runs, a change and the status after it."""

    async def run(*argv: str) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from switch_core.auto_route_admin import main; main()",
            *argv,
            env=_environment(command_config(rls_harness)),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate()
        assert process.returncode == 0, err.decode()
        assert "Traceback" not in err.decode()
        return json.loads(out)

    assert (await run("off", "--reason", "drill"))["auto_route"] == "off"
    assert (await run("status"))["reason"] == "drill"
