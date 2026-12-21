"""The lines a room gets, in an agent's name, about the device the agent runs
on: shared by the reply to a message (`recipient.py`) and the line for a message
held while the device woke that it never got to (`wake_deliveries.py`)."""

from __future__ import annotations


def _owner_ref(owner_handle: str | None) -> str:
    return f"my owner (@{owner_handle})" if owner_handle else "my owner"


def _hosted_block_message(code: str, owner_handle: str | None) -> str:
    owner = f"my owner ({owner_handle})" if owner_handle else "my owner"
    if code == "paused_by_switch":
        return (
            f"Switch has paused hosted agents for {owner}, so I can't answer. "
            "This message won't be answered later. Contact your workspace admin."
        )
    return (
        f"Hosted agents are turned off for {owner}, so I can't answer. This "
        "message won't be answered later. Ask your workspace admin to turn them "
        "back on."
    )


def _cloud_machine_stopped_message(machine: str, owner_handle: str | None) -> str:
    """A managed agent whose Switch Cloud machine its owner stopped: a message
    does not start it again."""
    return (
        f"My device, **{machine}**, is stopped, so I can't answer. "
        f"{_owner_ref(owner_handle).capitalize()} can start it again in Switch Console."
    )


def _cloud_machine_admin_stopped_message(machine: str) -> str:
    """A managed agent whose Switch Cloud machine a server administrator
    stopped: neither a message nor its owner can start it again."""
    return (
        f"My device, **{machine}**, was stopped by a server administrator, so "
        "I can't answer until they release it."
    )
