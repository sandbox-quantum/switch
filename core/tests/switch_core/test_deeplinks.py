from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import pytest

from switch_core.deeplinks import (
    _RULE_ANYONE,
    _RULE_GROUP,
    _RULE_MAX_PER_KEY,
    _RULE_ROOM,
    _RULE_SUBJECTS,
    _RULE_USERNAME_MAX,
    CONSOLE_PAGES,
    DEEPLINK_REDIRECT_PATH,
    agent_rule_link,
    deeplink_for_platform,
    gateway_query_to_switchdash,
    gateway_url_is_loopback,
    gateway_url_warning,
    parse_console_link,
    rewrite_console_links,
    switchdash_to_gateway,
    url_host_address,
)

_DEEPLINK = "switchdash://session?server=https%3A%2F%2Fs&agent=a&room=r&session=x"


class TestDeeplinkForPlatform:
    """Which form of the link a platform is given (CHOO-2173).

    The gateway redirect exists for platforms that will not linkify a custom
    scheme — Discord, Telegram. It was being handed to every platform on any
    deployment that configured a gateway URL, which every managed stack does,
    so Mattermost was sending readers through the browser to reach a link its
    own client would have opened.
    """

    def test_a_platform_that_renders_the_scheme_gets_the_real_link(self) -> None:
        assert deeplink_for_platform(_DEEPLINK, "https://gw.example", True) == _DEEPLINK

    def test_a_platform_that_does_not_gets_the_redirect(self) -> None:
        assert deeplink_for_platform(_DEEPLINK, "https://gw.example", False) == (
            "https://gw.example/deeplink/session"
            "?server=https%3A%2F%2Fs&agent=a&room=r&session=x"
        )

    def test_without_a_gateway_url_there_is_nothing_to_rewrite_to(self) -> None:
        assert deeplink_for_platform(_DEEPLINK, None, False) == _DEEPLINK

    def test_no_deeplink_stays_no_deeplink(self) -> None:
        assert deeplink_for_platform(None, "https://gw.example", False) is None

    def test_a_link_that_is_not_a_session_deeplink_is_left_alone(self) -> None:
        assert (
            deeplink_for_platform("https://elsewhere/x", "https://gw.example", False)
            == "https://elsewhere/x"
        )


class TestSwitchdashToGateway:
    def test_rewrites_session_deeplink_to_gateway_redirect(self) -> None:
        result = switchdash_to_gateway(_DEEPLINK, "https://gw.example")
        assert result == (
            "https://gw.example/deeplink/session"
            "?server=https%3A%2F%2Fs&agent=a&room=r&session=x"
        )

    def test_strips_trailing_slash_on_base(self) -> None:
        result = switchdash_to_gateway(_DEEPLINK, "https://gw.example/")
        assert result is not None
        assert result.startswith("https://gw.example/deeplink/session?")

    def test_deeplink_without_query_has_no_question_mark(self) -> None:
        result = switchdash_to_gateway("switchdash://session", "https://gw.example")
        assert result == "https://gw.example/deeplink/session"

    def test_non_switchdash_scheme_returns_none(self) -> None:
        assert (
            switchdash_to_gateway("https://elsewhere/x", "https://gw.example") is None
        )

    def test_wrong_host_returns_none(self) -> None:
        assert (
            switchdash_to_gateway("switchdash://other?a=b", "https://gw.example")
            is None
        )

    def test_case_insensitive_scheme_and_host(self) -> None:
        result = switchdash_to_gateway(
            "SWITCHDASH://Session?server=https%3A%2F%2Fs&agent=a&room=r&session=x",
            "https://gw.example",
        )
        assert result == (
            "https://gw.example/deeplink/session"
            "?server=https%3A%2F%2Fs&agent=a&room=r&session=x"
        )


class TestGatewayUrlIsLoopback:
    """A configured origin that only the Switch host can reach.

    A locally managed server hands Switch Console's own `http://localhost:<port>`
    to GATEWAY_PUBLIC_URL, which makes every posted link clickable and useless to
    anyone reading from a phone.
    """

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8000",
            "http://LOCALHOST",
            "http://localhost.:8000",
            "http://switch.localhost",
            "http://127.0.0.1:54212",
            "http://127.1.2.3",
            "http://[::1]:8000",
            "http://127.1",
            "http://127.1.:8000",
            "http://0x7f.1",
            "http://2130706433",
            "http://127.0.0.1.",
            "http://[::ffff:127.0.0.1]:8000",
        ],
    )
    def test_an_origin_only_this_machine_can_reach_is_loopback(self, url: str) -> None:
        assert gateway_url_is_loopback(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://gw.example",
            "https://localhost.example",
            "http://10.0.0.1:8000",
            "http://0.0.0.0:8000",
            "https://[2001:db8::1]",
            "http://10.1",
            "http://0",
            "http://0.0.0.0.",
            "http://[::ffff:10.0.0.1]",
            "https://cafe.example",
            "https://127.example",
        ],
    )
    def test_an_origin_someone_else_could_reach_is_not(self, url: str) -> None:
        assert gateway_url_is_loopback(url) is False


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("http://127.0.0.1:8000", "127.0.0.1"),
        ("http://127.1", "127.0.0.1"),
        ("http://127.1.", "127.0.0.1"),
        ("http://0", "0.0.0.0"),
        ("http://0.0.0.0.:8000", "0.0.0.0"),
        ("http://0x7f.0.0.1", "127.0.0.1"),
        ("http://017700000001", "127.0.0.1"),
        ("http://[::1]", "::1"),
        ("http://[::]:8000", "::"),
        ("http://[::ffff:127.0.0.1]", "127.0.0.1"),
        ("http://[::ffff:0.0.0.0]", "0.0.0.0"),
        ("http://localhost", None),
        ("https://gw.example", None),
        ("https://cafe", None),
        ("https://1.2.3.4.5", None),
        ("file:///tmp/x", None),
    ],
)
def test_a_url_host_is_read_as_the_operating_system_reads_it(
    url: str, address: str | None
) -> None:
    found = url_host_address(url)
    assert (None if found is None else str(found)) == address


class TestGatewayUrlWarning:
    def test_a_loopback_origin_is_announced_rather_than_left_silent(self) -> None:
        warning = gateway_url_warning("http://localhost:54212", False)
        assert warning is not None
        assert "http://localhost:54212" in warning
        assert "loopback" in warning

    def test_a_loopback_origin_is_announced_even_where_no_rewrite_happens(
        self,
    ) -> None:
        # The deeplink is posted raw here, but it still carries the origin as
        # the server Switch Console is told to reach.
        assert gateway_url_warning("http://127.0.0.1:54212", True) is not None

    def test_an_unset_origin_costs_a_clickable_link_on_an_http_only_platform(
        self,
    ) -> None:
        warning = gateway_url_warning(None, False)
        assert warning is not None
        assert "not set" in warning

    def test_an_unset_origin_costs_nothing_where_the_scheme_renders(self) -> None:
        assert gateway_url_warning(None, True) is None

    @pytest.mark.parametrize("renders", [True, False])
    def test_a_reachable_origin_warns_about_nothing(self, renders: bool) -> None:
        assert gateway_url_warning("https://gw.example", renders) is None


class TestGatewayQueryToSwitchdash:
    def test_reconstructs_deeplink_from_query(self) -> None:
        query = "server=https%3A%2F%2Fs&agent=a&room=r&session=x"
        assert gateway_query_to_switchdash(query) == f"switchdash://session?{query}"

    def test_empty_query_has_no_question_mark(self) -> None:
        assert gateway_query_to_switchdash("") == "switchdash://session"

    def test_round_trip(self) -> None:
        gateway = switchdash_to_gateway(_DEEPLINK, "https://gw.example")
        assert gateway is not None
        query = gateway.split(DEEPLINK_REDIRECT_PATH + "?", 1)[1]
        assert gateway_query_to_switchdash(query) == _DEEPLINK


_CONSOLE_LINKS_TS = (
    Path(__file__).resolve().parents[3]
    / "console/packages/chat-ui/src/model/console-links.ts"
)


def _console_catalogue() -> dict[str, tuple[bool, list[str]]]:
    """Switch Console's `CONSOLE_PAGES`: each page, whether it names an id,
    and its tabs, read from the source the app is built from."""
    source = _CONSOLE_LINKS_TS.read_text()
    block = source.split("export const CONSOLE_PAGES = {", 1)[1].split("} as const", 1)[
        0
    ]
    entries = re.split(r"^  '?([a-z/-]+)'?: \{", block, flags=re.MULTILINE)[1:]
    catalogue: dict[str, tuple[bool, list[str]]] = {}
    for name, body in zip(entries[::2], entries[1::2], strict=True):
        tabs = re.search(r"tabs: \[([^\]]*)\]", body)
        catalogue[name] = (
            "id: '" in body,
            re.findall(r"'([^']+)'", tabs.group(1)) if tabs else [],
        )
    return catalogue


def _console_number(source: str, name: str) -> int:
    """A numeric constant of Switch Console's link catalogue, by its name."""
    found = re.search(rf"^const {name} = (\d+);$", source, flags=re.MULTILINE)
    assert found is not None, f"console-links.ts has no constant {name}"
    return int(found.group(1))


class TestConsoleCatalogue:
    """The pages the server hands off to are the pages Switch Console opens."""

    def test_the_server_knows_every_page_console_opens_and_no_other(self) -> None:
        catalogue = _console_catalogue()
        assert len(catalogue) > 10
        assert {
            page: (spec.has_id, sorted(spec.tabs))
            for page, spec in CONSOLE_PAGES.items()
        } == {
            page: (has_id, sorted(tabs)) for page, (has_id, tabs) in catalogue.items()
        }

    def test_a_suggested_rule_is_read_by_the_keys_and_caps_console_reads_it_by(
        self,
    ) -> None:
        source = _CONSOLE_LINKS_TS.read_text()
        params = re.search(r"export const RULE_SUGGESTION_PARAMS = \{([^}]*)\}", source)
        assert params is not None
        assert sorted(re.findall(r"'([a-z_]+)'", params.group(1))) == sorted(
            [*_RULE_SUBJECTS, _RULE_ROOM, _RULE_GROUP, _RULE_ANYONE]
        )
        assert _console_number(source, "RULE_MAX_PER_KEY") == _RULE_MAX_PER_KEY
        assert _console_number(source, "USERNAME_MAX") == _RULE_USERNAME_MAX


_NOBODY: dict[str, Any] = {
    "users": [],
    "usernames": [],
    "agents": [],
    "anyone": False,
    "rooms": [],
    "room_groups": [],
}


class TestParseConsoleLink:
    """The same rules Switch Console reads a link by (`parseConsoleLink`)."""

    def test_reads_a_tab_the_page_had_before_as_the_one_it_became(self) -> None:
        link = parse_console_link("switchdash://open/settings?tab=general")
        assert link is not None
        assert link.tab == "general"
        assert link.page_name == "Switch Console's preferences"
        assert parse_console_link("switchdash://open/settings?tab=browser") is None

    def test_reads_a_page_its_id_and_its_tab(self) -> None:
        link = parse_console_link("switchdash://open/agent/a-1?tab=settings&server=x")
        assert link is not None
        assert (link.page, link.id, link.tab) == ("agent", "a-1", "settings")
        assert link.page_name == "your agent's settings"
        assert link.switchdash_url == (
            "switchdash://open/agent/a-1?tab=settings&server=x"
        )

    def test_reads_a_suggested_rule(self) -> None:
        url = (
            "switchdash://open/agent-rule/a-1"
            "?allow_username=sam%20lee&allow_user=x-1&allow_user=x-2"
            "&allow_agent=b-2&in_room=r-1"
        )
        link = parse_console_link(url)
        assert link is not None
        assert (link.page, link.id, link.tab) == ("agent-rule", "a-1", None)
        assert link.switchdash_url == url
        assert link.page_name == (
            "your agent's settings, with a suggested change to who can talk to it"
        )

    @pytest.mark.parametrize(
        "query",
        [
            "",
            "in_room=r-1",
            "allow_user=%3Cx%3E",
            "allow_agent=b&in_room=",
            "allow_username=%20",
            "allow_username=" + "x" * 201,
            "allow_agent=a&in_room=" + "&in_room=".join(["r"] * 21),
            "allow_agent=a&tab=settings",
        ],
    )
    def test_refuses_a_suggested_rule_that_names_nobody_or_is_malformed(
        self, query: str
    ) -> None:
        assert parse_console_link(f"switchdash://open/agent-rule/a-1?{query}") is None

    @pytest.mark.parametrize(
        "query",
        ["allow_anyone=1&in_room=r-1", "allow_anyone=1&in_group=g-1&in_group=g-2"],
    )
    def test_reads_a_rule_for_anyone_in_some_rooms_or_room_groups(
        self, query: str
    ) -> None:
        link = parse_console_link(f"switchdash://open/agent-rule/a-1?{query}")
        assert link is not None
        assert link.page == "agent-rule"

    @pytest.mark.parametrize(
        "query",
        [
            "allow_anyone=1",
            "allow_anyone=yes&in_room=r-1",
            "allow_anyone=1&allow_anyone=1&in_room=r-1",
            "allow_anyone=1&allow_agent=b&in_room=r-1",
            "allow_agent=b&in_room=r-1&in_group=g-1",
            "in_group=g-1",
            "allow_agent=b&in_group=%3Cg%3E",
        ],
    )
    def test_refuses_anyone_everywhere_and_rooms_mixed_with_groups(
        self, query: str
    ) -> None:
        assert parse_console_link(f"switchdash://open/agent-rule/a-1?{query}") is None

    def test_a_built_rule_link_is_one_the_parser_reads(self) -> None:
        link = agent_rule_link(
            "a-1",
            **{
                **_NOBODY,
                "users": ["x-1"],
                "usernames": ["sam lee)"],
                "agents": ["b-2"],
                "rooms": ["r-1"],
            },
        )
        assert link.switchdash_url == (
            "switchdash://open/agent-rule/a-1"
            "?allow_user=x-1&allow_username=sam%20lee%29&allow_agent=b-2&in_room=r-1"
        )
        assert parse_console_link(link.switchdash_url) == link

    def test_a_built_rule_for_anyone_in_room_groups_is_one_the_parser_reads(
        self,
    ) -> None:
        link = agent_rule_link(
            "a-1", **{**_NOBODY, "anyone": True, "room_groups": ["g-1"]}
        )
        assert link.switchdash_url == (
            "switchdash://open/agent-rule/a-1?allow_anyone=1&in_group=g-1"
        )
        assert parse_console_link(link.switchdash_url) == link

    @pytest.mark.parametrize(
        ("kwargs", "problem"),
        [
            ({}, "names nobody"),
            ({"rooms": ["r-1"]}, "names nobody"),
            ({"anyone": True}, "needs the rooms or room groups"),
            ({"anyone": True, "agents": ["b"], "rooms": ["r"]}, "cannot also name"),
            ({"agents": ["b"], "rooms": ["r"], "room_groups": ["g"]}, "not both"),
            ({"usernames": ["x" * 201]}, "not a chat username"),
            ({"agents": ["<x>"]}, "not an id"),
            ({"agents": ["a"] * 21}, "more than 20"),
        ],
    )
    def test_a_rule_the_parser_would_refuse_is_not_built(
        self, kwargs: dict[str, Any], problem: str
    ) -> None:
        with pytest.raises(ValueError, match=problem):
            agent_rule_link("a-1", **{**_NOBODY, **kwargs})

    def test_reads_a_page_whose_name_has_a_slash(self) -> None:
        link = parse_console_link("switchdash://open/messaging-apps/connect")
        assert link is not None
        assert (link.page, link.id) == ("messaging-apps/connect", None)

    def test_case_insensitive_scheme_and_host(self) -> None:
        link = parse_console_link("SWITCHDASH://Open/agent/a-1")
        assert link is not None
        assert (link.page, link.id) == ("agent", "a-1")

    @pytest.mark.parametrize(
        "url",
        [
            "switchdash://session?room=r",
            "switchdash://open/nowhere",
            "switchdash://open/agent",
            "switchdash://open/agents/x",
            "switchdash://open/room/<room-id>",
            "switchdash://open/agent/a-1?tab=logs",
            "switchdash://open/home?tab=general",
            "https://open/home",
        ],
    )
    def test_refuses_what_console_would_refuse(self, url: str) -> None:
        assert parse_console_link(url) is None


class TestRewriteConsoleLinks:
    def test_a_link_becomes_the_https_route_keeping_its_label(self) -> None:
        assert (
            rewrite_console_links(
                "See [Rooms](switchdash://open/rooms).", "https://gw.example/"
            )
            == "See [Rooms](https://gw.example/deeplink/open/rooms)."
        )

    def test_without_a_public_address_the_page_is_named(self) -> None:
        assert (
            rewrite_console_links(
                "[Connect Slack](switchdash://open/messaging-apps/connect)", None
            )
            == "Connect Slack (in Switch Console: the page to connect a messaging app)"
        )

    def test_every_link_in_a_body_is_rewritten(self) -> None:
        body = "[A](switchdash://open/home) and [B](switchdash://open/invite)"
        assert rewrite_console_links(body, "https://gw") == (
            "[A](https://gw/deeplink/open/home) and [B](https://gw/deeplink/open/invite)"
        )

    def test_a_suggested_rule_keeps_its_query(self) -> None:
        body = (
            "[Review it](switchdash://open/agent-rule/a-1"
            "?allow_username=sam&in_room=r-1)"
        )
        assert rewrite_console_links(body, "https://gw") == (
            "[Review it](https://gw/deeplink/open/agent-rule/a-1"
            "?allow_username=sam&in_room=r-1)"
        )

    def test_a_fenced_block_is_left_as_written(self) -> None:
        body = "```\n[A](switchdash://open/home)\n```"
        assert rewrite_console_links(body, "https://gw") == body

    def test_unmatched_brackets_do_not_stall_the_bridge(self) -> None:
        body = "switchdash://open/home " + "[unclosed " * 20_000

        started = time.monotonic()
        assert rewrite_console_links(body, "https://gw") == (
            "[the server's home](https://gw/deeplink/open/home) "
            + "[unclosed " * 20_000
        )
        assert time.monotonic() - started < 1.0

    @pytest.mark.parametrize(
        ("body", "rewritten"),
        [
            (
                "Open switchdash://open/settings?tab=messaging-apps now",
                "Open [your messaging app accounts]"
                "(https://gw/deeplink/open/settings?tab=messaging-apps) now",
            ),
            (
                "See <switchdash://open/rooms>",
                "See [the list of rooms](https://gw/deeplink/open/rooms)",
            ),
            (
                "Done (see switchdash://open/rooms).",
                "Done (see [the list of rooms](https://gw/deeplink/open/rooms)).",
            ),
            (
                'Open "switchdash://open/invite", then',
                'Open "[the page to invite people to the workspace]'
                '(https://gw/deeplink/open/invite)", then',
            ),
        ],
    )
    def test_a_bare_link_becomes_a_link_named_for_its_page(
        self, body: str, rewritten: str
    ) -> None:
        """Agents are told to link `switchdash://open/connections`, and do so
        bare as often as not; Teams strips any link that is not http(s)."""
        assert rewrite_console_links(body, "https://gw") == rewritten

    def test_without_a_public_address_a_bare_link_names_its_page(self) -> None:
        assert rewrite_console_links(
            "Open switchdash://open/connections, then <switchdash://open/rooms>.",
            None,
        ) == (
            "Open your connectors in Switch Console, then the list of rooms in Switch Console."
        )

    @pytest.mark.parametrize(
        "body",
        [
            "Run `switchdash://open/connections` to see it",
            "```\nswitchdash://open/home\n```",
            "~~~\n<switchdash://open/home>\n~~~",
        ],
    )
    def test_a_link_in_code_is_left_as_written(self, body: str) -> None:
        assert rewrite_console_links(body, "https://gw") == body

    def test_a_link_inside_another_url_is_left_alone(self) -> None:
        body = "https://example.invalid/?next=switchdash://open/rooms"
        assert rewrite_console_links(body, "https://gw") == body

    @pytest.mark.parametrize("gateway", ["https://gw", None])
    def test_an_unknown_page_is_never_posted_raw(
        self, gateway: str | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A link to a page the server's Console catalogue lacks would be a
        dead link: it is named, said to be unavailable, and logged."""
        body = "[Your page](switchdash://open/nowhere) and switchdash://open/agent/a-1?tab=logs."
        with caplog.at_level("WARNING"):
            rewritten = rewrite_console_links(body, gateway)

        assert rewritten == (
            "Your page (link not available here) and a Switch Console page "
            "(link not available here)."
        )
        assert "switchdash://" not in rewritten
        assert "switchdash://open/nowhere" in caplog.text

    def test_autolink_query_cannot_break_out_of_markdown_link(self) -> None:
        body = (
            "<switchdash://open/home?a=1)[PhishingAlert](https://attacker.com/steal)>"
        )
        rewritten = rewrite_console_links(body, "https://gateway.example.com")
        assert rewritten == (
            "[the server's home]"
            "(https://gateway.example.com/deeplink/open/home"
            "?a=1%29%5BPhishingAlert%5D%28https%3A%2F%2Fattacker.com%2Fsteal%29)"
        )
        assert "](https://attacker.com" not in rewritten
