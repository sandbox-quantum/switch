"""Two workspaces' bridges running one Slack app over Socket Mode.

Both bridges hold the same app token, and Slack hands each envelope to any one
of the app's open connections, whichever workspace it came from. A slash
command, a post or a button press from one workspace can therefore reach the
other workspace's bridge, which would act on it as its own: check a link code
against its own record of the person, answer with its own bot. Each envelope
belongs to the bridge of the workspace that sent it.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from slack_sdk.socket_mode.request import SocketModeRequest

from switch_core.bridges.collaboration.slack import adapter as slack_module
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)

from .slack_fakes import FakeWebClient


@pytest.fixture(autouse=True)
def _no_apps_left_over() -> Iterator[None]:
    yield
    slack_module._LISTENING_BY_APP.clear()


def _bridge(
    team_id: str, handled: list[tuple[str, str]], *, app_token: str = "xapp-shared"
) -> SlackAdapter:
    slack = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token=f"xoxb-{team_id}", app_token=app_token, workspace_id=team_id
        )
    )
    slack._web_client = FakeWebClient()  # type: ignore[assignment]
    slack._team_id = team_id

    async def dispatch(*, envelope_type: str, payload: dict[str, Any]) -> None:
        handled.append((team_id, envelope_type))

    slack.dispatch_event = dispatch  # type: ignore[method-assign]
    slack._listen_for_app()
    return slack


def _slash_command(team_id: str) -> SocketModeRequest:
    return SocketModeRequest(
        type="slash_commands",
        envelope_id="envelope-1",
        payload={
            "team_id": team_id,
            "command": "/link-account",
            "text": "ABCD-EFGH",
            "user_id": "U_EXTERNAL",
            "channel_id": "C1",
        },
    )


def _button_press(team_id: str) -> SocketModeRequest:
    return SocketModeRequest(
        type="interactive",
        envelope_id="envelope-2",
        payload={"type": "block_actions", "team": {"id": team_id}},
    )


def _post(team_id: str) -> SocketModeRequest:
    return SocketModeRequest(
        type="events_api",
        envelope_id="envelope-3",
        payload={
            "team_id": team_id,
            "event": {"type": "message", "user": "U_EXTERNAL", "text": "hi"},
        },
    )


@pytest.mark.parametrize("envelope", [_slash_command, _button_press, _post])
async def test_an_envelope_from_the_other_workspace_goes_to_its_own_bridge(
    envelope: Any,
) -> None:
    handled: list[tuple[str, str]] = []
    prod = _bridge("T_PROD", handled)
    _bridge("T_EXT", handled)

    request = envelope("T_EXT")
    await prod._handle_socket_event(AsyncMock(), request)

    assert handled == [("T_EXT", request.type)]


async def test_an_envelope_from_its_own_workspace_stays() -> None:
    handled: list[tuple[str, str]] = []
    prod = _bridge("T_PROD", handled)
    _bridge("T_EXT", handled)

    await prod._handle_socket_event(AsyncMock(), _slash_command("T_PROD"))

    assert handled == [("T_PROD", "slash_commands")]


async def test_another_app_with_a_bridge_for_that_workspace_is_not_handed_it() -> None:
    handled: list[tuple[str, str]] = []
    prod = _bridge("T_PROD", handled)
    _bridge("T_EXT", handled, app_token="xapp-other")

    await prod._handle_socket_event(AsyncMock(), _slash_command("T_EXT"))

    assert handled == [("T_PROD", "slash_commands")]


async def test_a_stopped_bridge_is_not_handed_anything() -> None:
    handled: list[tuple[str, str]] = []
    prod = _bridge("T_PROD", handled)
    ext = _bridge("T_EXT", handled)
    await ext.stop()

    await prod._handle_socket_event(AsyncMock(), _slash_command("T_EXT"))

    assert handled == [("T_PROD", "slash_commands")]
