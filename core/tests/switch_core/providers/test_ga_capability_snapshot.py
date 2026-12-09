"""What the five GA providers can do beyond running, as core decides it.

Taken before the per-provider lists became capability fields on the provider
table, so the values here are the lists' old values: the refactor must leave
every one of them as it was."""

from __future__ import annotations

from switch_core.management import service


def test_the_providers_a_machine_signs_in_through_a_browser() -> None:
    assert service.BROWSER_SIGN_IN == {
        "claude",
        "codex",
        "cursor",
        "antigravity",
        "opencode",
    }


def test_the_providers_a_cloud_device_signs_in_through_a_browser() -> None:
    assert service.CLOUD_BROWSER_SIGN_IN == {"claude", "codex", "cursor", "antigravity"}


def test_the_providers_whose_login_a_box_keeps_itself() -> None:
    assert service.KEPT_ON_BOX == {"cursor", "antigravity"}
