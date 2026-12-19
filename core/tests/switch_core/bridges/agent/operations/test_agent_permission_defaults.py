"""Provider defaults apply only to new agents and preserve explicit approval
choices; a bypass default, everywhere (Cursor) or on a Switch Cloud machine
(Pi), still waits for the owner, as any bypass does."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.agent.operations import agent_management


@pytest.mark.parametrize(
    ("provider", "settings", "cloud", "expected", "held"),
    [
        ("cursor", {}, False, (False, True), True),
        ("cursor", {"auto_approve": False}, False, (False, False), False),
        ("cursor", {"auto_mode": False}, False, (False, False), False),
        ("cursor", {}, True, (False, True), True),
        ("claude", {}, False, (True, False), False),
        ("claude", {}, True, (True, False), False),
        # No review of its own to turn on: on a person's own computer it
        # asks, rather than bypassing.
        ("pi", {}, False, (False, False), False),
        # On a Switch Cloud machine it starts with bypass on, which waits for
        # the owner as any bypass does; an explicit choice still wins.
        ("pi", {}, True, (False, True), True),
        ("pi", {"auto_approve": False}, True, (False, False), False),
        ("pi", {"auto_mode": False}, True, (False, False), False),
        ("kiro", {}, False, (False, False), False),
        ("kiro", {}, True, (False, False), False),
        # Auto mode that can run a risky command unasked starts off.
        ("droid", {}, False, (False, False), False),
        ("copilot", {}, False, (False, False), False),
        ("goose", {}, False, (True, False), False),
    ],
)
async def test_new_agent_permission_defaults(
    monkeypatch, provider, settings, cloud, expected, held
):
    create = AsyncMock(return_value={})
    hold = AsyncMock(return_value={"status": "awaiting_confirmation"})
    placement = SimpleNamespace(workspaces_dir=None, machine_id="laptop", cloud=cloud)
    monkeypatch.setattr(
        agent_management,
        "permitted_to_manage",
        AsyncMock(
            return_value=SimpleNamespace(
                tenant_id="workspace", owner=SimpleNamespace(id="owner")
            )
        ),
    )
    monkeypatch.setattr(
        agent_management,
        "_management",
        lambda: SimpleNamespace(
            create_agent=create, check_new_agent=AsyncMock(return_value=placement)
        ),
    )
    monkeypatch.setattr(agent_management, "get_protocol", lambda: None)
    monkeypatch.setattr(agent_management, "get_agent_id", lambda: "asker")
    monkeypatch.setattr(
        agent_management, "require_connected_room", AsyncMock(return_value="room")
    )
    monkeypatch.setattr(agent_management, "hold_new_agent", hold)
    monkeypatch.setattr(agent_management, "record_new_agent_by_agent", AsyncMock())
    await agent_management.create_agent(
        name="helper",
        description="Help",
        machine="laptop",
        provider=provider,
        **settings,
    )
    if held:
        create.assert_not_awaited()
        spec = hold.await_args.kwargs["spec"]
        assert hold.await_args.kwargs["confirming"] == ("auto_approve",)
    else:
        hold.assert_not_awaited()
        spec = create.await_args.args[2]
    assert (spec.auto_mode, spec.auto_approve) == expected
