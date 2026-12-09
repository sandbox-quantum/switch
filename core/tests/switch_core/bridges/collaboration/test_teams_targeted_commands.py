"""A command picked from Teams' `/` menu is answered privately.

Teams sends such a command as a targeted message: only the app sees it, and
Teams takes no reply to it. So Switch answers its sender with a targeted
message of its own, in the conversation it came in, and tells everyone else
only what changed the room, naming who changed it.
https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/targeted-messages
"""

from __future__ import annotations

import asyncio
from typing import Any

from switch_core.bridges.collaboration.models import InboundCommand
from switch_core.bridges.collaboration.teams import adapter as teams_adapter
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorRefused,
    BotConnectorThrottled,
)
from switch_core.clients.admin_messages import AdminMessageType

_CHANNEL = "19:abc@thread.tacv2"
_GROUP_CHAT = "19:grp@thread.v2"
_ADA = {"id": "29:ada", "name": "Ada Lovelace", "aadObjectId": "aad-1"}


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Connector:
    def __init__(
        self,
        *,
        refuse_targeted: bool = False,
        throttle_targeted: int = 0,
        throttle_public: int = 0,
    ) -> None:
        self.new_posts: list[tuple[str, dict[str, Any]]] = []
        self.replies: list[tuple[str, dict[str, Any]]] = []
        self.targeted: list[tuple[str, dict[str, Any]]] = []
        self._refuse_targeted = refuse_targeted
        self._throttle_targeted = throttle_targeted
        self._throttle_public = throttle_public

    async def create_channel_thread(
        self,
        *,
        service_url: str,
        channel_id: str,
        tenant_id: str,
        activity: dict[str, Any],
    ) -> tuple[str, str]:
        if self._throttle_public:
            self._throttle_public -= 1
            raise BotConnectorThrottled("slow down", status=429, retry_after=0.5)
        self.new_posts.append((channel_id, activity))
        return f"{channel_id};messageid=new", "post-new"

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.replies.append((conversation_id, activity))
        return "msg-reply"

    async def send_targeted(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        if self._refuse_targeted:
            raise BotConnectorRefused("Bad argument", status=400, retry_after=None)
        if self._throttle_targeted:
            self._throttle_targeted -= 1
            raise BotConnectorThrottled("slow down", status=429, retry_after=0.5)
        self.targeted.append((conversation_id, activity))
        return f"msg-private-{len(self.targeted)}"


def _adapter(
    connector: _Connector | None = None,
) -> tuple[TeamsAdapter, _Connector, list[InboundCommand]]:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-9",
            team_id="team-7",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    connector = connector or _Connector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example"
    adapter._channel_type[_CHANNEL] = "channel_public"
    commands: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_command = on_command  # type: ignore[assignment]
    adapter._on_message = None  # type: ignore[assignment]
    return adapter, connector, commands


def _channel_activity(
    activity_id: str, text: str, *, targeted: bool, root: str | None = None
) -> dict[str, Any]:
    recipient: dict[str, Any] = {"id": "28:app-123", "name": "Switch"}
    if targeted:
        recipient["isTargeted"] = True
    return {
        "type": "message",
        "id": activity_id,
        "serviceUrl": "https://smba.example/amer/",
        "text": text,
        "from": _ADA,
        "recipient": recipient,
        "conversation": {
            "id": f"{_CHANNEL};messageid={root or activity_id}",
            "conversationType": "channel",
        },
        "channelData": {"channel": {"id": _CHANNEL}},
    }


def test_a_command_from_the_menu_is_answered_to_its_sender_alone() -> None:
    adapter, connector, commands = _adapter()
    _run(adapter._dispatch_activity(_channel_activity("500", "help", targeted=True)))
    assert [(c.command, c.message_ref) for c in commands] == [("help", "500")]

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Available commands",
            "500",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert connector.new_posts == [] and connector.replies == []
    [(conversation, activity)] = connector.targeted
    assert conversation == f"{_CHANNEL};messageid=500"
    assert activity["recipient"] == {"id": "29:ada", "name": "Ada Lovelace"}
    assert {"type": "targetedMessageInfo", "messageId": "500"} in activity["entities"]
    assert "Available commands" in activity["text"]


def test_a_change_to_the_room_is_told_to_everyone_naming_who_made_it() -> None:
    adapter, connector, _ = _adapter()
    _run(
        adapter._dispatch_activity(
            _channel_activity("501", "invite-agent @helper", targeted=True)
        )
    )

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Added **helper** to this room.",
            "501",
            message_type=AdminMessageType.ROOM_CHANGE,
        )
    )

    assert len(connector.targeted) == 1
    # At the channel root a targeted message has no post to join, so the line
    # opens one; it is never addressed to the targeted message.
    [(channel, public)] = connector.new_posts
    assert channel == _CHANNEL
    assert public["text"].startswith("Ada Lovelace used")
    assert "!invite-agent @helper" in public["text"]
    assert "Added" in public["text"] and "helper" in public["text"]
    assert connector.replies == []


def test_a_command_that_failed_is_not_told_to_the_room() -> None:
    adapter, connector, _ = _adapter()
    _run(
        adapter._dispatch_activity(
            _channel_activity("502", "invite-agent @nobody", targeted=True)
        )
    )

    _run(
        adapter.admin_message(
            _CHANNEL,
            "No agent named `nobody`.",
            "502",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert len(connector.targeted) == 1
    assert connector.new_posts == [] and connector.replies == []


def test_a_command_picked_inside_a_post_is_answered_and_told_there() -> None:
    adapter, connector, commands = _adapter()
    _run(
        adapter._dispatch_activity(
            _channel_activity(
                "503", "remove-agent @helper", targeted=True, root="post-1"
            )
        )
    )
    # Its own thread in the room, so its answer names it rather than the post.
    assert commands[0].root_id is None

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Removed **helper** from this room.",
            "503",
            message_type=AdminMessageType.ROOM_CHANGE,
        )
    )

    assert [c for c, _ in connector.targeted] == [f"{_CHANNEL};messageid=post-1"]
    assert [c for c, _ in connector.replies] == [f"{_CHANNEL};messageid=post-1"]
    assert connector.new_posts == []


def test_an_agents_answer_to_a_menu_command_is_private_too() -> None:
    adapter, connector, _ = _adapter()
    _run(
        adapter._dispatch_activity(
            _channel_activity("504", "reset @helper", targeted=True)
        )
    )

    _run(adapter.send_message(_CHANNEL, "helper", "Session reset.", "504"))

    assert [c for c, _ in connector.targeted] == [f"{_CHANNEL};messageid=504"]
    assert connector.new_posts == [] and connector.replies == []


def test_a_typed_command_is_still_answered_under_itself() -> None:
    adapter, connector, _ = _adapter()
    _run(
        adapter._dispatch_activity(
            _channel_activity("505", "<at>Switch</at> !list-agents", targeted=False)
        )
    )

    _run(
        adapter.admin_message(
            _CHANNEL,
            "No agents here.",
            "505",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert connector.targeted == []
    assert [c for c, _ in connector.replies] == [f"{_CHANNEL};messageid=505"]


def test_a_menu_command_is_not_the_post_later_replies_join() -> None:
    # An untied reply goes to the post the channel last spoke in. A targeted
    # message is not a post anyone else can see, so it never becomes that.
    adapter, connector, _ = _adapter()
    _run(adapter._dispatch_activity(_channel_activity("post-1", "hi", targeted=False)))
    _run(
        adapter._dispatch_activity(
            _channel_activity("506", "list-agents", targeted=True)
        )
    )

    _run(adapter.send_message(_CHANNEL, "helper", "an answer"))

    assert [c for c, _ in connector.replies] == [f"{_CHANNEL};messageid=post-1"]


def test_a_menu_command_in_a_group_chat_is_answered_privately_in_the_chat() -> None:
    adapter, connector, _ = _adapter()
    _run(
        adapter._dispatch_activity(
            {
                "type": "message",
                "id": "507",
                "serviceUrl": "https://smba.example/amer/",
                "text": "help",
                "from": _ADA,
                "recipient": {"id": "28:app-123", "isTargeted": True},
                "conversation": {"id": _GROUP_CHAT, "conversationType": "groupChat"},
            }
        )
    )

    _run(
        adapter.admin_message(
            _GROUP_CHAT,
            "Available commands",
            "507",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert [c for c, _ in connector.targeted] == [_GROUP_CHAT]
    assert connector.replies == []


def test_where_teams_refuses_the_private_answer_it_is_posted_naming_who_asked() -> None:
    adapter, connector, _ = _adapter(_Connector(refuse_targeted=True))
    _run(adapter._dispatch_activity(_channel_activity("508", "help", targeted=True)))

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Available commands",
            "508",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    [(channel, public)] = connector.new_posts
    assert channel == _CHANNEL
    assert public["text"].startswith("For Ada Lovelace, who used")
    assert "Available commands" in public["text"]
    assert connector.replies == []


def test_a_long_private_answer_is_split_and_every_part_stays_private() -> None:
    adapter, connector, _ = _adapter()
    _run(adapter._dispatch_activity(_channel_activity("520", "list", targeted=True)))
    long_answer = "\n\n".join(f"line {n} " + "x" * 400 for n in range(80))

    _run(
        adapter.admin_message(
            _CHANNEL,
            long_answer,
            "520",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert connector.new_posts == [] and connector.replies == []
    assert len(connector.targeted) > 1
    for _, activity in connector.targeted:
        assert activity["recipient"] == {"id": "29:ada", "name": "Ada Lovelace"}


def test_a_throttled_private_answer_is_retried_privately(monkeypatch: Any) -> None:
    async def no_wait(delay: float) -> None:
        return None

    monkeypatch.setattr(teams_adapter.asyncio, "sleep", no_wait)
    adapter, connector, _ = _adapter(_Connector(throttle_targeted=1))
    _run(adapter._dispatch_activity(_channel_activity("521", "help", targeted=True)))

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Available commands",
            "521",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert connector.new_posts == [] and connector.replies == []
    [(_, activity)] = connector.targeted
    assert "Available commands" in activity["text"]


def test_a_refused_private_answer_with_a_mention_goes_out_once_after_a_throttle(
    monkeypatch: Any,
) -> None:
    """The public answer and the line naming who asked are one post, so the
    retry after a 429 cannot leave the line twice, the first with nothing
    under it."""

    async def no_wait(delay: float) -> None:
        return None

    monkeypatch.setattr(teams_adapter.asyncio, "sleep", no_wait)
    adapter, connector, _ = _adapter(
        _Connector(refuse_targeted=True, throttle_public=1)
    )
    adapter._mention_targets["grace"] = "aad-2"
    _run(adapter._dispatch_activity(_channel_activity("530", "help", targeted=True)))

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Ask @grace about it",
            "530",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    [(_, public)] = connector.new_posts
    assert public["text"].startswith("For Ada Lovelace, who used")
    assert "Ask" in public["text"]
    assert public["entities"]


def test_a_private_answer_with_code_is_a_private_card() -> None:
    """Drawn as a card for the code in it, and still sent to its sender
    alone: what marks it private sits on the activity, beside the card,
    whose mention stays in the card."""
    adapter, connector, _ = _adapter()
    adapter._mention_targets["grace"] = "aad-2"
    _run(adapter._dispatch_activity(_channel_activity("540", "help", targeted=True)))

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Ask @grace, or run:\n```\n!help agents\n```",
            "540",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    assert connector.new_posts == [] and connector.replies == []
    [(conversation, activity)] = connector.targeted
    assert conversation == f"{_CHANNEL};messageid=540"
    assert activity["recipient"] == {"id": "29:ada", "name": "Ada Lovelace"}
    assert activity["entities"] == [{"type": "targetedMessageInfo", "messageId": "540"}]
    card = activity["attachments"][0]["content"]
    assert [e["type"] for e in card["body"]] == ["TextBlock", "CodeBlock"]
    assert card["body"][1]["codeSnippet"] == "!help agents"
    assert [e["mentioned"]["id"] for e in card["msteams"]["entities"]] == ["aad-2"]


def test_a_refused_private_card_is_posted_under_a_line_naming_who_asked() -> None:
    adapter, connector, _ = _adapter(_Connector(refuse_targeted=True))
    _run(adapter._dispatch_activity(_channel_activity("541", "help", targeted=True)))

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Run:\n```\n!help agents\n```",
            "541",
            message_type=AdminMessageType.COMMAND_RESULT,
        )
    )

    [(channel, public)] = connector.new_posts
    assert channel == _CHANNEL
    assert "recipient" not in public
    body = public["attachments"][0]["content"]["body"]
    assert body[0]["text"].startswith("For Ada Lovelace, who used")
    assert [e["type"] for e in body[1:]] == ["TextBlock", "CodeBlock"]


def test_a_room_change_whose_private_answer_is_refused_is_said_in_public_once() -> None:
    """The public answer already names who ran the command; the room is not
    told what changed a second time."""
    adapter, connector, _ = _adapter(_Connector(refuse_targeted=True))
    _run(
        adapter._dispatch_activity(
            _channel_activity("601", "invite-agent @helper", targeted=True)
        )
    )

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Added **helper** to this room.",
            "601",
            message_type=AdminMessageType.ROOM_CHANGE,
        )
    )

    public = [a["text"] for _, a in connector.new_posts] + [
        a["text"] for _, a in connector.replies
    ]
    assert len(public) == 1, public
    assert public[0].startswith("For Ada Lovelace, who used")


def test_an_agents_public_answer_does_not_hide_a_later_room_change() -> None:
    adapter, connector, _ = _adapter(_Connector(refuse_targeted=True))
    _run(
        adapter._dispatch_activity(
            _channel_activity("602", "invite-agent @helper", targeted=True)
        )
    )
    _run(adapter.send_message(_CHANNEL, "helper", "On it", "602"))
    connector._refuse_targeted = False

    _run(
        adapter.admin_message(
            _CHANNEL,
            "Added **helper** to this room.",
            "602",
            message_type=AdminMessageType.ROOM_CHANGE,
        )
    )

    told = [
        a.get("text", "")
        for _, a in connector.new_posts + connector.replies
        if "used `!invite-agent" in a.get("text", "")
    ]
    assert len(told) == 1
