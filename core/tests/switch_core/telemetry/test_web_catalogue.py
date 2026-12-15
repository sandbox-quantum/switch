"""The web dashboard's copy of the web catalogue says what the server's does.

The server refuses any event that is not in `WEB_CATALOGUE`, so a dashboard
whose list has drifted sends events that are lost, with a 400 nobody reads.
This reads the dashboard's list (`gateway/src/telemetry/events.ts`, between
its markers) and holds the two equal: every event, every property and every
value.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from switch_core.gateway.ui import PAGE_PATHS
from switch_core.telemetry.catalogue import TelemetryCatalogueError
from switch_core.telemetry.web_catalogue import (
    PAGE_ROUTE,
    WEB_CATALOGUE,
    validate_web,
)

_EVENTS_TS = (
    Path(__file__).resolve().parents[4] / "gateway" / "src" / "telemetry" / "events.ts"
)

# `page_viewed.page` lists no values in the dashboard: any of its routes.
_ROUTE = "route"


def _dashboard_catalogue() -> dict[str, dict[str, list[str]]]:
    source = _EVENTS_TS.read_text()
    block = source.split("// catalogue:start", 1)[1].split("// catalogue:end", 1)[0]
    literal = block.split("=", 1)[1].rsplit("as const", 1)[0]
    quoted = re.sub(r"(?m)^(\s*)([A-Za-z_][A-Za-z0-9_]*):", r'\1"\2":', literal)
    trimmed = re.sub(r",(\s*[}\]])", r"\1", quoted)
    return json.loads(trimmed)  # type: ignore[no-any-return]


def _server_catalogue() -> dict[str, dict[str, list[str]]]:
    return {
        event: {name: sorted(getattr(kind, "values")) for name, kind in spec.items()}
        for event, spec in WEB_CATALOGUE.items()
    }


def test_the_dashboard_lists_every_event_and_property_the_server_takes() -> None:
    dashboard = _dashboard_catalogue()
    server = _server_catalogue()
    assert {event: sorted(spec) for event, spec in dashboard.items()} == {
        event: sorted(spec) for event, spec in server.items()
    }


@pytest.mark.parametrize("event", sorted(WEB_CATALOGUE))
def test_the_dashboard_lists_the_values_the_server_takes(event: str) -> None:
    dashboard = _dashboard_catalogue()[event]
    for name, values in _server_catalogue()[event].items():
        if WEB_CATALOGUE[event][name] is PAGE_ROUTE:
            assert dashboard[name] == [_ROUTE]
        else:
            assert sorted(dashboard[name]) == values, f"{event}.{name}"


def test_every_page_the_server_serves_is_a_route_the_dashboard_may_name() -> None:
    for path in PAGE_PATHS:
        assert re.sub(r"\{[^}]+\}", ":id", path) in PAGE_ROUTE.values


def test_a_page_is_never_named_by_its_address() -> None:
    validate_web("page_viewed", {"page": "/chats/agents/:id"})
    with pytest.raises(TelemetryCatalogueError):
        validate_web("page_viewed", {"page": "/chats/agents/a1b2c3"})
