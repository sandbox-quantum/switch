"""Every sender an agent, for adapter tests that send as one.

An adapter learns who is an agent from the presentation resolver the bridge
core installs (`PlatformAdapter.set_agent_presentation_resolver`); without one
it labels nobody. A test that builds an adapter on its own and sends as an
agent installs this, so the sender is drawn and labelled as the bridge would
draw an agent with no display name or icon of its own.
"""

from __future__ import annotations

from typing import Any

from switch_core.bridges.collaboration.adapter import AgentPresentation


def every_sender_an_agent(adapter: Any) -> None:
    async def resolver(name: str) -> AgentPresentation | None:
        return AgentPresentation(display_name=None, icon_url=None)

    adapter.set_agent_presentation_resolver(resolver)
