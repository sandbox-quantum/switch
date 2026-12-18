"""What the five GA providers can do beyond running, as core decides it.

Taken before the per-provider lists became capability fields on the provider
table, so the values here are the lists' old values: the refactor must leave
every one of them as it was."""

from __future__ import annotations

from switch_core.feature_flags import ADDITIONAL_AGENT_PROVIDERS
from switch_core.providers.registry import (
    browser_sign_in_offered,
    kept_on_box,
    provider_ids,
)
from switch_core.providers.schema import providers_schema

GA = {"claude", "codex", "cursor", "antigravity", "opencode"}


def test_the_providers_a_machine_signs_in_through_a_browser() -> None:
    offered = {p for p in provider_ids() if browser_sign_in_offered(p, cloud=False)}
    assert {p for p in offered if p in GA} == {
        "claude",
        "codex",
        "cursor",
        "antigravity",
        "opencode",
    }
    # Flagged providers signed in through a browser since: Copilot by GitHub's
    # device flow, Kiro by its AWS Builder ID device flow, Muse Code by Meta's
    # device flow.
    assert offered - GA == {"copilot", "kiro", "muse"}


def test_the_providers_a_cloud_device_signs_in_through_a_browser() -> None:
    assert {p for p in provider_ids() if browser_sign_in_offered(p, cloud=True)} == {
        "claude",
        "codex",
        "cursor",
        "antigravity",
        "muse",
        # Its device sign-in ends in a token given like a pasted one, not kept on the box.
        "copilot",
        # Its subscription sign-in, on a box only.
        "qwen",
        # Flagged since: their ChatGPT sign-in, through Codex's, on a box alone.
        "pi",
        "cline",
    }


def test_the_providers_whose_login_a_box_keeps_itself() -> None:
    assert {p for p in provider_ids() if kept_on_box(p)} == {
        "cursor",
        "antigravity",
        "muse",
        "qwen",
    }


def test_the_web_is_served_the_auto_mode_its_shortcut_lists_named() -> None:
    # The web's old `WITHOUT_AUTO_MODE` (Cursor) and `UNREVIEWED_AUTO_MODE`
    # (OpenCode), now read from the served providers list.
    served = {
        p["id"]: p
        for p in providers_schema({ADDITIONAL_AGENT_PROVIDERS: False})["providers"]
    }
    assert {i for i, p in served.items() if not p["supports_auto_mode"]} == {"cursor"}
    assert {i for i, p in served.items() if not p["new_agent_auto_mode"]} == {
        "opencode"
    }
