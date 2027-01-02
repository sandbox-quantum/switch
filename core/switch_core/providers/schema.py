"""The providers and their advanced-configuration fields, as the gateway
serves them to every client — Switch Console builds the advanced form of each
agent, its own and managed ones, from these."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from switch_core.providers.registry import (
    AgentProvider,
    agent_providers,
    offered_providers,
)


def capabilities_wire(provider: AgentProvider) -> dict[str, Any]:
    """What Switch can do for `provider` beyond running it, as clients read
    it: the logins it can be given (with the model providers a `model-key`
    one can be for), its browser sign-in, Switch Cloud (without its egress
    hosts, which only the deployment needs) and sending this computer's
    sign-in, and whether a message sent while its agent works can reach the
    running turn."""
    cloud = provider.cloud
    return {
        "login_kinds": list(provider.login_kinds),
        "browser_sign_in": (
            None
            if provider.browser_sign_in is None
            else {
                "account": provider.browser_sign_in.account,
                **({"cloud_only": True} if provider.browser_sign_in.cloud_only else {}),
            }
        ),
        "cloud": (
            None
            if cloud is None
            else {
                "login": cloud.login,
                "login_modes": dict(cloud.login_modes),
                "browser_sign_in": cloud.browser_sign_in,
                "login_kinds": list(cloud.login_kinds),
                "model_providers": list(cloud.model_providers),
            }
        ),
        "local_sign_in": provider.local_sign_in,
        "model_key": (
            None
            if provider.model_key is None
            else {
                "providers": list(provider.model_key.providers),
                "model": provider.model_key.model,
                "base_url": provider.model_key.base_url,
            }
        ),
        "steers_mid_turn": provider.steers_mid_turn,
    }


def auto_mode_wire(provider: AgentProvider) -> dict[str, bool]:
    """How auto mode stands for `provider`, as clients read it: whether it has
    an auto mode to offer, and the permissions a new agent on it starts with
    when its creator does not say, on any machine and on a Switch Cloud
    machine."""
    return {
        "supports_auto_mode": provider.supports_auto_mode,
        "new_agent_auto_mode": provider.new_agent_auto_mode,
        "new_agent_auto_approve": provider.new_agent_auto_approve,
        "new_agent_auto_approve_on_cloud": provider.new_agent_auto_approve_on_cloud,
    }


def advanced_config_schema() -> dict[str, Any]:
    """Every provider's fields, as `GET /gateway/management/advanced-config`
    serves them."""
    return {
        "providers": {
            provider.id: {
                "fields": [field.wire() for field in provider.advanced_fields]
            }
            for provider in agent_providers()
        }
    }


def providers_schema(flags: Mapping[str, bool]) -> dict[str, Any]:
    """Every provider a new definition can name with `flags`, in the order a
    client offers them, as `GET /gateway/management/providers` serves them."""
    return {
        "providers": [
            {
                "id": provider.id,
                "label": provider.label,
                "advanced_fields": [field.wire() for field in provider.advanced_fields],
                **auto_mode_wire(provider),
                **capabilities_wire(provider),
            }
            for provider in offered_providers(flags)
        ]
    }
