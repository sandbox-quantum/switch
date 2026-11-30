"""A room's routing mode, resolved from its own choice, its workspace's
default and the server's (`decision/routing.py`)."""

from __future__ import annotations

import logging

import pytest

from switch_core.decision.routing import (
    ResolvedRouting,
    RoomRouting,
    RoutingMode,
    legacy_routing_in,
    parse_default,
    resolve_routing,
    room_routing_in,
    routing_metadata,
)

AUTO = RoutingMode.AUTO_ROUTE
FOLLOW_UPS = RoutingMode.FOLLOW_UPS
MENTIONS = RoutingMode.MENTIONS_ONLY
ONE_AGENT = RoutingMode.ONE_AGENT


class TestTheDefaultsChain:
    def test_a_room_that_never_chose_follows_the_server(self) -> None:
        assert resolve_routing(None, None, AUTO) == ResolvedRouting(
            AUTO, None, "server_default"
        )
        assert resolve_routing({}, None, MENTIONS) == ResolvedRouting(
            MENTIONS, None, "server_default"
        )

    def test_the_workspace_default_wins_over_the_server(self) -> None:
        assert resolve_routing({}, FOLLOW_UPS, AUTO) == ResolvedRouting(
            FOLLOW_UPS, None, "workspace_default"
        )

    def test_a_change_of_workspace_default_reaches_a_room_that_never_chose(
        self,
    ) -> None:
        room = {"created_by_kind": "user"}

        assert resolve_routing(room, AUTO, FOLLOW_UPS).mode is AUTO
        assert resolve_routing(room, MENTIONS, FOLLOW_UPS).mode is MENTIONS

    @pytest.mark.parametrize(
        ("mode", "agent_id"),
        [(AUTO, None), (FOLLOW_UPS, None), (MENTIONS, None), (ONE_AGENT, "a-1")],
    )
    def test_the_room_s_own_choice_wins(
        self, mode: RoutingMode, agent_id: str | None
    ) -> None:
        room = {"routing": {"mode": mode.value, "agent_id": agent_id}}

        assert resolve_routing(room, MENTIONS, AUTO) == ResolvedRouting(
            mode, agent_id, "own"
        )


class TestTheOlderSwitches:
    """Read where a room has no `routing`, as the migration maps them."""

    @pytest.mark.parametrize(
        ("metadata", "expected"),
        [
            ({}, None),
            ({"follow_ups_off": True}, None),
            ({"auto_route_on": "yes"}, None),
            ({"auto_route_on": True}, RoomRouting(AUTO, None)),
            ({"auto_route_on": True, "follow_ups_off": True}, RoomRouting(AUTO, None)),
            ({"auto_route_on": False}, RoomRouting(FOLLOW_UPS, None)),
            (
                {"auto_route_on": False, "follow_ups_off": True},
                RoomRouting(MENTIONS, None),
            ),
            ({"main_agent_id": "a-1"}, RoomRouting(ONE_AGENT, "a-1")),
            (
                {"main_agent_id": "a-1", "auto_route_on": True},
                RoomRouting(ONE_AGENT, "a-1"),
            ),
            (
                {"main_agent_id": "a-1", "follow_ups_off": True},
                RoomRouting(ONE_AGENT, "a-1"),
            ),
            ({"main_agent_id": ""}, None),
            (
                {"main_agent_id": 7, "auto_route_on": False},
                RoomRouting(FOLLOW_UPS, None),
            ),
        ],
    )
    def test_each_combination(
        self, metadata: dict[str, object], expected: RoomRouting | None
    ) -> None:
        assert legacy_routing_in(metadata) == expected
        assert room_routing_in(metadata) == expected

    def test_routing_wins_over_them(self) -> None:
        metadata = {
            "routing": {"mode": "mentions_only", "agent_id": None},
            "auto_route_on": True,
        }

        assert room_routing_in(metadata) == RoomRouting(MENTIONS, None)

    @pytest.mark.parametrize(
        "raw",
        [
            "auto_route",
            {"mode": "sometimes"},
            {"mode": "one_agent"},
            {"mode": "one_agent", "agent_id": ""},
        ],
    )
    def test_a_routing_this_release_cannot_read_falls_back_with_a_warning(
        self, raw: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            choice = room_routing_in({"routing": raw, "auto_route_on": False})

        assert choice == RoomRouting(FOLLOW_UPS, None)
        assert "not one this release can read" in caplog.text


class TestWritingIt:
    @pytest.mark.parametrize(
        "choice",
        [
            RoomRouting(AUTO, None),
            RoomRouting(FOLLOW_UPS, None),
            RoomRouting(MENTIONS, None),
            RoomRouting(ONE_AGENT, "a-1"),
        ],
    )
    def test_the_older_switches_say_the_same_mode(self, choice: RoomRouting) -> None:
        keys = routing_metadata(choice)
        written = {key: value for key, value in keys.items() if value is not None}
        older = {key: value for key, value in written.items() if key != "routing"}

        assert room_routing_in(written) == choice
        assert legacy_routing_in(older) == choice

    def test_none_removes_every_key(self) -> None:
        assert routing_metadata(None) == {
            "routing": None,
            "auto_route_on": None,
            "follow_ups_off": None,
            "main_agent_id": None,
        }

    def test_one_agent_needs_an_agent_and_no_other_mode_takes_one(self) -> None:
        with pytest.raises(ValueError, match="needs an agent"):
            RoomRouting(ONE_AGENT, None)
        with pytest.raises(ValueError, match="takes no agent"):
            RoomRouting(AUTO, "a-1")


class TestDefaults:
    @pytest.mark.parametrize("mode", [AUTO, FOLLOW_UPS, MENTIONS])
    def test_a_default_mode(self, mode: RoutingMode) -> None:
        assert parse_default(mode.value) is mode

    def test_none_is_none(self) -> None:
        assert parse_default(None) is None

    @pytest.mark.parametrize("value", ["one_agent", "sometimes"])
    def test_a_value_that_is_no_default_is_none_with_a_warning(
        self, value: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            assert parse_default(value) is None
        assert "does not know as a default" in caplog.text
