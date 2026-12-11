"""`switch-auto-route`: the operator turning auto-route off for the whole
server, and back on, without a restart (`decision/gate.py`,
`operator_commands.py`).

- `switch-auto-route off [--reason TEXT]` turns it off on every replica:
  auto-route rooms follow the follow-up rules instead, and no message is sent
  to any decision service. Rooms' own settings are untouched.
- `switch-auto-route on [--reason TEXT]` turns it back on, restoring
  auto-route wherever rooms have it.
- `switch-auto-route status` shows whether it is off, why, and since when.

Each prints what it did as JSON. Run it where switch-core runs, with the same
configuration: the setting is a row in `server_settings`, the running servers
hear of the change over the signal bus at once, and each re-reads the row
every ten seconds in case it missed the signal. It is the operator's alone:
there is no room command or dashboard route for it, so a workspace admin has
no way to reach it. Each change is recorded in the server's audit log with no
actor and `PLATFORM_OPERATOR_COMMAND` set.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.audit import (
    PLATFORM_OPERATOR_COMMAND,
    ServerAuditAction,
    record_server_audit_event,
)
from switch_core.db.stores.server_settings_store import (
    AUTO_ROUTE_DISABLED_KEY,
    AutoRouteSwitch,
    ServerSettingsStore,
)
from switch_core.decision.gate import AUTO_ROUTE_CHANGED_SIGNAL
from switch_core.operator_commands import database, run, signals
from switch_core.signals import SignalBus
from switch_core.tenant_context import no_tenant

COMMAND = "switch-auto-route"


def report(switch: AutoRouteSwitch) -> dict[str, Any]:
    return {
        "auto_route": "off" if switch.disabled else "on",
        "reason": switch.reason,
        "updated_at": None
        if switch.updated_at is None
        else switch.updated_at.isoformat(),
    }


async def read_switch(
    session_factory: async_sessionmaker[AsyncSession],
) -> AutoRouteSwitch:
    with no_tenant():
        async with session_factory() as session:
            return await ServerSettingsStore().auto_route(session)


async def set_switch(
    session_factory: async_sessionmaker[AsyncSession],
    bus: SignalBus,
    *,
    disabled: bool,
    reason: str | None,
) -> dict[str, Any]:
    """Store the switch, record it in the server's audit log, and tell the
    running servers. Set again to what it already is, it is stored and
    recorded all the same (with the new reason), and `changed` is false."""
    with no_tenant():
        async with session_factory() as session:
            store = ServerSettingsStore()
            before = await store.auto_route(session)
            after = await store.set_auto_route(
                session, disabled=disabled, reason=reason
            )
            await record_server_audit_event(
                session,
                actor_user_id=None,
                action=ServerAuditAction.AUTO_ROUTE_TURNED_OFF
                if disabled
                else ServerAuditAction.AUTO_ROUTE_TURNED_ON,
                target_type="server_setting",
                target_id=AUTO_ROUTE_DISABLED_KEY,
                details={
                    "reason": reason,
                    "was": "off" if before.disabled else "on",
                    PLATFORM_OPERATOR_COMMAND: True,
                },
            )
            await session.commit()
    bus.publish(AUTO_ROUTE_CHANGED_SIGNAL)
    return {**report(after), "changed": before.disabled != disabled}


async def _run(config: SwitchConfig, arguments: argparse.Namespace) -> int:
    async with database(config, restricted=False) as session_factory:
        if arguments.action == "status":
            print(json.dumps(report(await read_switch(session_factory)), indent=2))
            return 0
        async with signals(config, session_factory, COMMAND) as bus:
            done = await set_switch(
                session_factory,
                bus,
                disabled=arguments.action == "off",
                reason=arguments.reason,
            )
    print(json.dumps(done, indent=2))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=COMMAND,
        description=(
            "Turn auto-route off for the whole server, or back on, without a "
            "restart. While it is off, auto-route rooms follow the follow-up "
            "rules and no decision service is asked. Run it where switch-core "
            "runs, with the same configuration; every replica follows within "
            "about ten seconds, and each change is recorded in the server's "
            "audit log."
        ),
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for action, helped in (
        ("off", "Turn auto-route off on every replica."),
        ("on", "Turn auto-route back on."),
    ):
        command = sub.add_parser(action, help=helped)
        command.add_argument(
            "--reason", help="Why; kept with the setting and in the audit log."
        )
    sub.add_parser("status", help="Show whether auto-route is off, and why.")
    return parser


def main() -> None:
    run(_parser(), _run)
