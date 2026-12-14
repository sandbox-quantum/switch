"""The Switch bot listens on Mattermost, as an agent's bot does.

A person adding it to a channel is Switch being added there, as adding the app
is on other platforms: the channel gets a room, owned by whoever added it, and
its welcome. Switch adding its own bot to post a notice, or Mattermost putting
it in a team's default channels, is neither. In a channel with no agent in it,
the bot's socket is the only way a post, such as a typed `!invite-agent`,
reaches Switch; a direct message to it is not handed on.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundAppJoin, InboundCommand

_SWITCH_BOT = "switch-bot-1"
_SWITCH_ADMIN = "admin-1"
_PERSON = "person-1"
_NEW1 = {"id": "c-new1", "type": "O", "name": "new1", "display_name": "new1"}
_OFF = {"id": "c-off", "type": "O", "name": "off-topic", "display_name": "Off-Topic"}


class _Users:
    def get_user(self, user_id: str) -> dict[str, str]:
        return {"id": user_id, "username": "ada"}


class _Driver:
    users = _Users()


def _adapter(connected: set[str] | None = None) -> tuple[MattermostAdapter, list[Any]]:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )
    adapter._admin_driver = _Driver()  # type: ignore[assignment]
    adapter._admin_user_id = _SWITCH_ADMIN
    adapter._admin_bot_id = _SWITCH_BOT
    adapter._bridge_bot_ids.add(_SWITCH_BOT)
    adapter.set_hold_check(lambda: True)
    adapter.set_member_sync_hooks(
        bridged_channels=lambda: connected or set(), request_sync=lambda ids: None
    )
    seen: list[Any] = []

    async def record(event: Any) -> None:
        seen.append(event)

    adapter._on_app_joined = record
    adapter._on_message = record
    adapter._on_command = record
    return adapter, seen


def _hear(adapter: MattermostAdapter, event: dict[str, Any]) -> None:
    loop = asyncio.new_event_loop()
    dispatched: list[Any] = []
    adapter._main_loop = loop
    adapter._dispatch = lambda coro, _loop: dispatched.append(coro)  # type: ignore[method-assign]
    try:
        loop.run_until_complete(adapter._switch_bot_event(json.dumps(event)))
        for coro in dispatched:
            loop.run_until_complete(coro)
    finally:
        loop.close()


def _posted(
    channel: dict[str, str],
    post: dict[str, Any],
    *,
    channel_type: str | None = None,
) -> dict[str, Any]:
    return {
        "event": "posted",
        "data": {
            "post": json.dumps({"channel_id": channel["id"], **post}),
            "channel_type": channel_type or channel["type"],
            "channel_name": channel["name"],
            "channel_display_name": channel["display_name"],
        },
    }


def _added(channel: dict[str, str], *, by: str, added: str = _SWITCH_BOT) -> dict:
    return _posted(
        channel,
        {
            "id": f"add-{channel['id']}-{by}-{added}",
            "type": "system_add_to_channel",
            "user_id": by,
            "message": "switch-admin added to the channel by ada.",
            "props": {"addedUserId": added, "userId": by},
        },
    )


def test_a_person_adding_the_switch_bot_is_switch_joining_the_channel() -> None:
    adapter, seen = _adapter()

    _hear(adapter, _added(_NEW1, by=_PERSON))

    assert seen == [
        InboundAppJoin(
            channel_id="c-new1",
            channel_type="channel_public",
            channel_name="new1",
            added_by_external_user_id=_PERSON,
        )
    ]


def test_switch_adding_its_own_bot_to_post_a_notice_is_no_join() -> None:
    adapter, seen = _adapter()

    _hear(adapter, _added(_NEW1, by=_SWITCH_ADMIN))

    assert seen == []


def test_someone_else_being_added_is_no_join() -> None:
    adapter, seen = _adapter()

    _hear(adapter, _added(_NEW1, by=_PERSON, added="person-2"))

    assert seen == []


def test_a_team_default_channel_nobody_connected_is_not_joined() -> None:
    adapter, seen = _adapter()

    _hear(adapter, _added(_OFF, by=_PERSON))

    assert seen == []


def test_the_same_add_heard_twice_joins_once() -> None:
    adapter, seen = _adapter()

    _hear(adapter, _added(_NEW1, by=_PERSON))
    _hear(adapter, _added(_NEW1, by=_PERSON))

    assert len(seen) == 1


def test_a_command_in_a_channel_with_no_agent_reaches_switch() -> None:
    adapter, seen = _adapter()

    _hear(
        adapter,
        _posted(
            _NEW1,
            {"id": "p-1", "user_id": _PERSON, "message": "!invite-agent @helper"},
        ),
    )

    [command] = seen
    assert isinstance(command, InboundCommand)
    assert (command.channel_id, command.command) == ("c-new1", "invite-agent")


def test_a_direct_message_to_the_switch_bot_is_not_handed_on() -> None:
    adapter, seen = _adapter()

    _hear(
        adapter,
        _posted(
            _NEW1,
            {"id": "p-dm", "user_id": _PERSON, "message": "hello"},
            channel_type="D",
        ),
    )

    assert seen == []
