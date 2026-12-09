"""What the five GA providers can do beyond running, as core decides it.

Taken before the per-provider lists became capability fields on the provider
table, so the values here are the lists' old values: the refactor must leave
every one of them as it was."""

from __future__ import annotations

from switch_core.providers.registry import (
    browser_sign_in_offered,
    kept_on_box,
    provider_ids,
)


def test_the_providers_a_machine_signs_in_through_a_browser() -> None:
    assert {p for p in provider_ids() if browser_sign_in_offered(p, cloud=False)} == {
        "claude",
        "codex",
        "cursor",
        "antigravity",
        "opencode",
    }


def test_the_providers_a_cloud_device_signs_in_through_a_browser() -> None:
    assert {p for p in provider_ids() if browser_sign_in_offered(p, cloud=True)} == {
        "claude",
        "codex",
        "cursor",
        "antigravity",
    }


def test_the_providers_whose_login_a_box_keeps_itself() -> None:
    assert {p for p in provider_ids() if kept_on_box(p)} == {"cursor", "antigravity"}
