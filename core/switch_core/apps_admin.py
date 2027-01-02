"""Operator CLIs for Switch Apps rollout and official catalog management.

- `switch-apps status`
- `switch-apps rollout-mode <allowlist|enabled_by_default> [--reason "..."]`
- `switch-apps enable (--org <id> | --workspace <id>) [--reason "..."]`
- `switch-apps disable (--org <id> | --workspace <id>) [--reason "..."]`
- `switch-apps inherit (--org <id> | --workspace <id>) [--reason "..."]`
- `switch-apps disable-app <tenant_id> <slug> [--reason "..."]`
- `switch-apps enable-app <tenant_id> <slug> [--reason "..."]`

- `switch-official-apps sync --dir <path>`
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Literal

from switch_core.apps.access import AppsAccessGate
from switch_core.apps.official_catalog import sync_official_apps_from_directory
from switch_core.config import SwitchConfig
from switch_core.feature_flags import apps_enabled
from switch_core.operator_commands import database, run, signals


def _apps_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="switch-apps",
        description="Manage per-organization and per-workspace Switch Apps access.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "status", help="Show server rollout mode, organizations, and workspaces"
    )

    mode = sub.add_parser("rollout-mode", help="Set the server default rollout mode")
    mode.add_argument("mode", choices=["allowlist", "enabled_by_default"])
    mode.add_argument("--reason", default="")

    for action in ("enable", "disable", "inherit"):
        cmd = sub.add_parser(
            action, help=f"{action.capitalize()} Apps for an org or workspace"
        )
        target = cmd.add_mutually_exclusive_group(required=True)
        target.add_argument("--org", dest="org_id", help="Organization id")
        target.add_argument(
            "--workspace", dest="tenant_id", help="Workspace (tenant) id"
        )
        cmd.add_argument("--reason", default="")

    for action in ("disable-app", "enable-app"):
        cmd = sub.add_parser(action, help=f"Operator kill-switch: {action}")
        cmd.add_argument("tenant_id")
        cmd.add_argument("slug")
        cmd.add_argument("--reason", default="")

    return parser


async def _run_apps_command(config: SwitchConfig, args: argparse.Namespace) -> int:
    async with database(config, restricted=False) as session_factory:
        async with signals(config, session_factory, "switch-apps") as bus:
            gate = AppsAccessGate(
                session_factory,
                flag_enabled=apps_enabled(config.feature_flags),
                default_rollout_mode=config.apps_rollout_mode,
                signal_bus=bus,
            )
            if args.command == "status":
                overview = await gate.list_rollout_overview()
                print(f"Apps flag enabled: {overview['flagEnabled']}")
                print(f"Rollout mode:      {overview['rolloutMode']}")
                for org in overview["organizations"]:
                    org_state = (
                        "inherit"
                        if org["appsEnabled"] is None
                        else ("enabled" if org["appsEnabled"] else "disabled")
                    )
                    print(f"\nOrg {org['name']} ({org['id']}) [{org_state}]")
                    for ws in org["workspaces"]:
                        ws_own = (
                            "inherit"
                            if ws["appsEnabled"] is None
                            else ("enabled" if ws["appsEnabled"] else "disabled")
                        )
                        eff = "ON" if ws["effectiveEnabled"] else "OFF"
                        print(
                            f"  {ws['id']}  {ws['name']}  override={ws_own}  "
                            f"effective={eff} ({ws['effectiveSource']})  "
                            f"apps={ws['installedApps']}"
                        )
                if overview["unassignedWorkspaces"]:
                    print("\nUnassigned workspaces:")
                    for ws in overview["unassignedWorkspaces"]:
                        eff = "ON" if ws["effectiveEnabled"] else "OFF"
                        print(
                            f"  {ws['id']}  {ws['name']}  effective={eff} ({ws['effectiveSource']})"
                        )
            elif args.command == "rollout-mode":
                new_mode: Literal["allowlist", "enabled_by_default"] = args.mode
                await gate.set_rollout_mode(
                    new_mode, actor_user_id=None, reason=args.reason
                )
                print(f"Set apps_rollout_mode = {new_mode}")
            elif args.command in ("enable", "disable", "inherit"):
                value: bool | None = (
                    True
                    if args.command == "enable"
                    else (False if args.command == "disable" else None)
                )
                if args.org_id:
                    await gate.set_organization_enabled(
                        args.org_id, value, actor_user_id=None, reason=args.reason
                    )
                    print(f"Organization {args.org_id}: apps_enabled = {value}")
                else:
                    await gate.set_workspace_enabled(
                        args.tenant_id, value, actor_user_id=None, reason=args.reason
                    )
                    print(f"Workspace {args.tenant_id}: apps_enabled = {value}")
            elif args.command in ("disable-app", "enable-app"):
                disabled = args.command == "disable-app"
                await gate.set_app_operator_disabled(
                    args.tenant_id,
                    args.slug,
                    disabled,
                    actor_user_id=None,
                    reason=args.reason,
                )
                print(
                    f"Workspace {args.tenant_id} app {args.slug}: "
                    f"disabled_by_operator = {disabled}"
                )
    return 0


def main() -> None:
    run(_apps_parser(), _run_apps_command)


def _official_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="switch-official-apps",
        description="Sync built official Switch Apps into the global catalog.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="Sync built app folders from a directory")
    sync.add_argument(
        "--dir",
        dest="directory",
        required=True,
        help="Directory containing built <slug>/app.json + <slug>/ui/ folders",
    )
    return parser


async def _run_official_command(config: SwitchConfig, args: argparse.Namespace) -> int:
    async with database(config, restricted=False) as session_factory:
        results = await sync_official_apps_from_directory(
            session_factory, Path(args.directory)
        )
        for item in results:
            print(f"{item['slug']}: v{item['version']} ({item['status']})")
        print(f"{len(results)} official app(s) processed")
    return 0


def official_apps_main() -> None:
    run(_official_parser(), _run_official_command)
