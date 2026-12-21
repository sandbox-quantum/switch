"""Links to Switch Console pages on each chat platform.

An agent (switch-buddy above all) points a person at a Console page with a
Markdown link to `switchdash://open/…`. Slack, Discord, Telegram and Teams
cannot open that scheme: Slack wrote it as a link its clients ignore, Discord
left it as text, Telegram made it tap-to-copy code and Teams stripped it to
"()". So the bridge rewrites it to the server's https handoff route, keeping
the label, or names the page in words when the server has no public address.
"""

from __future__ import annotations

import json

import pytest

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.ui_spec import parse_ui_spec
from tests.switch_core.bridges.collaboration.test_room_wide_mention_rendering import (
    ADAPTERS,
)
from tests.switch_core.bridges.collaboration.test_teams_sdk_only import (
    AGENT,
    CHANNEL,
    ROOT,
    _teams,
)

GATEWAY = "https://switch.example"
BODY = "Open [Agent settings](switchdash://open/agent/abc?tab=settings) to change it."
HTTPS = "https://switch.example/deeplink/open/agent/abc?tab=settings"


def _adapter(platform: str, gateway_public_url: str | None) -> PlatformAdapter:
    adapter = ADAPTERS[platform]()
    adapter.set_gateway_public_url(gateway_public_url)
    return adapter


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("slack", f"Open <{HTTPS}|Agent settings> to change it."),
        ("discord", f"Open [Agent settings]({HTTPS}) to change it."),
        ("telegram", f'Open <a href="{HTTPS}">Agent settings</a> to change it.'),
        ("teams", f"Open [Agent settings]({HTTPS}) to change it."),
        ("webex", f"Open [Agent settings]({HTTPS}) to change it."),
        ("lark", f"Open [Agent settings]({HTTPS}) to change it."),
    ],
)
def test_platforms_that_cannot_open_the_scheme_get_an_https_link(
    platform: str, expected: str
) -> None:
    adapter = _adapter(platform, GATEWAY)

    assert not adapter.renders_custom_url_schemes
    assert adapter.translate_outbound(BODY) == expected


def test_mattermost_allowing_the_scheme_gets_the_link_unchanged() -> None:
    adapter = _adapter("mattermost", GATEWAY)

    assert adapter.renders_custom_url_schemes
    assert adapter.translate_outbound(BODY) == BODY


@pytest.mark.parametrize(
    "platform", ["slack", "discord", "telegram", "teams", "webex", "lark"]
)
def test_without_a_public_address_the_page_is_named_in_words(platform: str) -> None:
    adapter = _adapter(platform, None)

    rendered = adapter.translate_outbound(BODY)

    assert "Agent settings (in Switch Console: your agent's settings)" in rendered
    assert "switchdash://" not in rendered
    assert "http" not in rendered


def test_a_link_inside_code_is_left_as_written() -> None:
    adapter = _adapter("discord", GATEWAY)
    body = "Write `[x](switchdash://open/home)` like that."

    assert adapter.translate_outbound(body) == body


def test_a_link_to_a_page_console_does_not_have_is_not_posted_raw() -> None:
    adapter = _adapter("discord", GATEWAY)
    body = "[Nowhere](switchdash://open/nowhere)"

    assert adapter.translate_outbound(body) == "Nowhere (link not available here)"


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        (
            "slack",
            "Open <https://switch.example/deeplink/open/connections|your connectors>.",
        ),
        (
            "discord",
            "Open [your connectors](https://switch.example/deeplink/open/connections).",
        ),
        (
            "teams",
            "Open [your connectors](https://switch.example/deeplink/open/connections).",
        ),
    ],
)
def test_a_bare_link_is_made_an_https_link_too(platform: str, expected: str) -> None:
    adapter = _adapter(platform, GATEWAY)

    assert adapter.translate_outbound("Open switchdash://open/connections.") == expected


def test_only_the_links_are_rewritten_for_text_a_platform_draws_itself() -> None:
    """A Teams card's text is not run through mention rendering, so it takes
    the link rewrite alone."""
    adapter = _adapter("teams", GATEWAY)

    assert adapter.with_openable_console_links(
        "Ask @reviewer at switchdash://open/rooms"
    ) == (
        "Ask @reviewer at [the list of rooms](https://switch.example/deeplink/open/rooms)"
    )
    mattermost = _adapter("mattermost", GATEWAY)
    assert mattermost.with_openable_console_links(BODY) == BODY


def test_a_session_deeplink_is_not_a_console_page_link() -> None:
    adapter = _adapter("discord", GATEWAY)
    body = "[Session](switchdash://session?room=r)"

    assert adapter.translate_outbound(body) == body


async def test_a_teams_card_links_a_console_page_over_https() -> None:
    """A card's text is drawn by Teams, which strips a `switchdash://` link
    to "()", and is not given mention markup."""
    adapter, connector = _teams()
    adapter.set_gateway_public_url(GATEWAY)
    adapter.prime_mention_targets({"alice": "aad-alice"})
    spec = parse_ui_spec(
        {
            "root": "card",
            "elements": {
                "card": {"type": "Card", "props": {}, "children": ["t"]},
                "t": {
                    "type": "Text",
                    "props": {
                        "content": "@alice: [Rooms](switchdash://open/rooms) or "
                        "switchdash://open/connections"
                    },
                    "children": [],
                },
            },
        }
    )

    await adapter.send_ui_message(
        CHANNEL, AGENT, spec, "body", ROOT, room_wide_mention=False
    )

    card = connector.sends[0]["activity"]["attachments"][0]["content"]
    drawn = json.dumps(card["body"])
    assert "[Rooms](https://switch.example/deeplink/open/rooms)" in drawn
    assert (
        "[your connectors](https://switch.example/deeplink/open/connections)" in drawn
    )
    assert "switchdash://" not in drawn
    assert "<at>" not in drawn
