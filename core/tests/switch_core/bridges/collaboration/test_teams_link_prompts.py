"""Confirming a chat account link by tapping a number in Microsoft Teams.

The bot opens the account's one-to-one chat with the Switch app, as the
Welcome! hand-off does, and sends the prompt as a card with a button per number
and a last `Not me`. A press comes back as an option's press does, a position
and the prompt's token, on the activity the prompt was sent as, so the card can
be replaced with what happened. Someone the bot cannot open that chat with is
told to post the code.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from switch_core.account_links import PROMPT_TOKEN_PREFIX, is_prompt_token
from switch_core.bridges.collaboration.link_prompts import NOT_ME_LABEL, compose_prompt
from switch_core.bridges.collaboration.models import (
    DirectMessageUnavailable,
    DirectPrompt,
    InboundInteraction,
)
from switch_core.bridges.collaboration.session.renderers import (
    parse_answer_position,
    position_action,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    _publication_ref,
)
from switch_core.bridges.collaboration.teams.cards import ANSWER_VERB
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorRefused,
    BotConnectorThrottled,
    BotConnectorUnavailable,
)
from switch_core.bridges.collaboration.teams.graph import GraphError

from .test_teams_personal_chat import PERSON, SERVICE_URL, _Connector
from .test_teams_personal_chat import _adapter as _personal_chat_adapter

# A prompt token as `new_prompt_token` shapes it, built so no scanner reads it
# as a credential.
PROMPT_TOKEN = f"{PROMPT_TOKEN_PREFIX}fixture"
ROSTER = {"19:team-default@thread.tacv2": {PERSON: "29:me"}}
CHAT = "a:chat-with-29:me"
PROMPT_ID = "1:prompt"


class _PromptConnector(_Connector):
    """The personal-chat connector, plus what posting and replacing the
    prompt answer."""

    def __init__(
        self,
        rosters: dict[str, dict[str, str]],
        *,
        lookup_error: Exception | None,
        open_error: Exception | None,
        send_error: Exception | None,
        update_error: Exception | None,
    ) -> None:
        super().__init__(rosters, lookup_error=lookup_error, open_error=open_error)
        self.send_error = send_error
        self.update_error = update_error
        self.sends: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.sends.append(
            {
                "service_url": service_url,
                "conversation_id": conversation_id,
                "activity": activity,
            }
        )
        if self.send_error is not None:
            raise self.send_error
        return PROMPT_ID

    async def update_activity(
        self,
        *,
        service_url: str,
        conversation_id: str,
        activity_id: str,
        activity: dict[str, Any],
    ) -> None:
        self.updates.append(
            {
                "service_url": service_url,
                "conversation_id": conversation_id,
                "activity_id": activity_id,
                "activity": activity,
            }
        )
        if self.update_error is not None:
            raise self.update_error


def _adapter(
    *,
    joined: list[str] | None = None,
    rosters: dict[str, dict[str, str]] | None = None,
    lookup_error: Exception | None = None,
    open_error: Exception | None = None,
    send_error: Exception | None = None,
    update_error: Exception | None = None,
    service_url: str | None = SERVICE_URL,
) -> tuple[TeamsAdapter, _PromptConnector, list[InboundInteraction]]:
    rosters = ROSTER if rosters is None else rosters
    adapter, _, _ = _personal_chat_adapter(
        joined=["team-default"] if joined is None else joined,
        rosters=rosters,
        service_url=service_url,
    )
    connector = _PromptConnector(
        rosters,
        lookup_error=lookup_error,
        open_error=open_error,
        send_error=send_error,
        update_error=update_error,
    )
    adapter._connector = connector  # type: ignore[assignment]
    seen: list[InboundInteraction] = []

    async def record(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(record)
    return adapter, connector, seen


def _prompt() -> DirectPrompt:
    return compose_prompt(
        platform="Microsoft Teams",
        choices=[17, 42, 63],
        token=PROMPT_TOKEN,
        way_back="Back to Switch: https://switch.example/settings/messaging-apps",
    )


def _card(activity: dict[str, Any]) -> dict[str, Any]:
    return dict(activity["attachments"][0]["content"])


def _buttons(activity: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        action
        for block in _card(activity)["body"]
        if block.get("type") == "ActionSet"
        for action in block["actions"]
    ]


def _text(activity: dict[str, Any]) -> str:
    return "\n".join(
        str(block["text"])
        for block in _card(activity)["body"]
        if block.get("type") == "TextBlock"
    )


def _press(action: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """The invoke Teams delivers when the person presses `action` on the
    prompt."""
    activity: dict[str, Any] = {
        "type": "invoke",
        "name": "adaptiveCard/action",
        "serviceUrl": SERVICE_URL,
        "conversation": {"id": CHAT, "conversationType": "personal"},
        "channelData": {"tenant": {"id": "tenant-9"}},
        "replyToId": PROMPT_ID,
        "from": {"id": "29:me", "aadObjectId": PERSON, "name": "Alice"},
        "value": {
            "action": {
                "type": "Action.Execute",
                "verb": action["verb"],
                "data": action["data"],
            },
            "trigger": "manual",
        },
    }
    activity.update(overrides)
    return activity


# ── Sending ──────────────────────────────────────────────────────────────────


async def test_the_adapter_says_it_can_send_a_prompt_once_started() -> None:
    adapter, _, _ = _adapter()

    assert adapter.direct_prompt_unavailable() is None


async def test_an_adapter_that_takes_no_presses_sends_no_prompt() -> None:
    adapter, _, _ = _adapter()
    adapter._on_interaction = None

    assert "use the code" in (adapter.direct_prompt_unavailable() or "")


async def test_an_adapter_that_is_not_started_sends_no_prompt() -> None:
    adapter, _, _ = _adapter()
    adapter._connector = None

    assert "isn't connected" in (adapter.direct_prompt_unavailable() or "")
    with pytest.raises(DirectMessageUnavailable):
        await adapter.send_direct_prompt(PERSON, _prompt())


async def test_the_prompt_goes_to_the_accounts_chat_with_the_switch_app() -> None:
    adapter, connector, _ = _adapter()

    ref = await adapter.send_direct_prompt(PERSON, _prompt())

    # Opened with the id the team's roster gives the person, as the Welcome!
    # hand-off opens it.
    assert connector.opened == [
        {
            "service_url": SERVICE_URL,
            "bot_id": "28:app-123",
            "member_id": "29:me",
            "tenant_id": "tenant-9",
        }
    ]
    assert [send["conversation_id"] for send in connector.sends] == [CHAT]
    assert ref == _publication_ref(SERVICE_URL, CHAT, PROMPT_ID)
    assert adapter._channel_type[CHAT] == "direct"
    assert adapter._service_url[CHAT] == SERVICE_URL


async def test_the_card_says_what_the_prompt_says_and_how_to_get_back() -> None:
    adapter, connector, _ = _adapter()

    await adapter.send_direct_prompt(PERSON, _prompt())

    activity = connector.sends[0]["activity"]
    text = _text(activity)
    assert "linking this Microsoft Teams account" in text
    assert f"**{NOT_ME_LABEL}**" in text
    assert "https://switch.example/settings/messaging-apps" in text
    # What a client that cannot draw the card, or a notification, shows.
    assert "linking this Microsoft Teams account" in _card(activity)["fallbackText"]
    assert "linking this Microsoft Teams account" in activity["summary"]


async def test_each_label_is_a_button_in_order_and_not_me_is_last() -> None:
    adapter, connector, _ = _adapter()

    await adapter.send_direct_prompt(PERSON, _prompt())

    buttons = _buttons(connector.sends[0]["activity"])
    # The number alone, not "1. 17" as an option is titled.
    assert [button["title"] for button in buttons] == ["17", "42", "63", NOT_ME_LABEL]
    assert [button.get("style") for button in buttons] == [
        None,
        None,
        None,
        "destructive",
    ]
    assert all(button["type"] == "Action.Execute" for button in buttons)
    # Action.Execute needs the newer schema; an older one drops the card.
    assert _card(connector.sends[0]["activity"])["version"] == "1.5"


async def test_each_button_reads_back_as_its_position_and_the_prompts_token() -> None:
    adapter, connector, seen = _adapter()
    ref = await adapter.send_direct_prompt(PERSON, _prompt())
    buttons = _buttons(connector.sends[0]["activity"])

    for button in buttons:
        assert button["verb"] == ANSWER_VERB
        answer = await adapter._dispatch_activity(_press(button))
        assert answer is not None and answer["statusCode"] == 200

    assert [parse_answer_position(press.action_id) for press in seen] == [1, 2, 3, 4]
    assert [press.action_id for press in seen] == [
        position_action(position) for position in (1, 2, 3, 4)
    ]
    # What sends a press to the link prompt rather than to a card, and the
    # reference the prompt is replaced through.
    assert all(press.value == PROMPT_TOKEN for press in seen)
    assert all(is_prompt_token(press.value) for press in seen)
    assert all(press.message_ref == ref for press in seen)
    # Who pressed is what Teams says, by the id Switch records Teams accounts
    # by, which is what a prompt is checked against.
    assert all(press.sender_id == PERSON for press in seen)


# ── When it can't be sent ────────────────────────────────────────────────────


async def test_an_account_in_no_team_with_the_app_is_told_to_use_the_code() -> None:
    adapter, connector, _ = _adapter(
        joined=[],
        open_error=BotConnectorRefused("403 Forbidden", status=403, retry_after=None),
    )

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "team the Switch app is in" in str(raised.value)
    assert str(raised.value).endswith("use the code instead.")
    assert connector.sends == []


async def test_an_account_outside_the_directory_is_told_to_use_the_code() -> None:
    adapter, connector, _ = _adapter()

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt("not-a-directory-id", _prompt())

    assert "directory" in str(raised.value)
    assert connector.opened == []


async def test_a_bridge_that_has_not_heard_from_teams_is_told_to_use_the_code() -> None:
    adapter, connector, _ = _adapter(service_url=None)
    adapter._default_service_url = None

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "hasn't heard from Microsoft Teams" in str(raised.value)
    assert connector.opened == []


async def test_a_roster_teams_will_not_read_is_told_to_use_the_code() -> None:
    adapter, _, _ = _adapter(
        lookup_error=BotConnectorThrottled(
            "429 Too Many Requests", status=429, retry_after=None
        )
    )

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "use the code instead" in str(raised.value)


async def test_a_directory_graph_will_not_read_is_told_to_use_the_code() -> None:
    adapter, _, _ = _adapter()

    async def refuse(*, user_id: str) -> list[dict[str, Any]]:
        raise GraphError("403 Forbidden", status=403)

    adapter._graph.list_joined_teams = refuse  # type: ignore[union-attr,method-assign]

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "use the code instead" in str(raised.value)


async def test_a_throttled_send_is_told_to_use_the_code() -> None:
    adapter, _, _ = _adapter(
        send_error=BotConnectorThrottled(
            "429 Too Many Requests", status=429, retry_after=None
        )
    )

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "limiting" in str(raised.value)


async def test_a_refused_send_says_how_teams_answered() -> None:
    adapter, _, _ = _adapter(
        send_error=BotConnectorRefused(
            "400 BadRequest", status=400, retry_after=None, code="BadSyntax"
        )
    )

    with pytest.raises(DirectMessageUnavailable) as raised:
        await adapter.send_direct_prompt(PERSON, _prompt())

    assert "(400 BadSyntax)" in str(raised.value)


async def test_an_outage_is_left_to_the_caller_to_report() -> None:
    """`deliver_prompt` logs what it did not expect and tells the person
    Teams didn't take the message."""
    adapter, _, _ = _adapter(
        send_error=BotConnectorUnavailable("503", status=503, retry_after=None)
    )

    with pytest.raises(BotConnectorUnavailable):
        await adapter.send_direct_prompt(PERSON, _prompt())


# ── The link, and the answer ─────────────────────────────────────────────────


async def test_the_link_opens_the_chat_with_the_switch_app() -> None:
    adapter, _, _ = _adapter()
    ref = await adapter.send_direct_prompt(PERSON, _prompt())

    assert adapter.direct_prompt_link(ref) == (
        "https://teams.microsoft.com/l/chat/0/0?users=28:app-123&tenantId=tenant-9"
    )


async def test_an_answered_prompt_is_replaced_and_loses_its_buttons() -> None:
    adapter, connector, _ = _adapter()
    ref = await adapter.send_direct_prompt(PERSON, _prompt())

    await adapter.settle_direct_prompt(ref, "✅ Linked this account to **Ada**.")

    assert len(connector.updates) == 1
    update = connector.updates[0]
    assert (update["service_url"], update["conversation_id"]) == (SERVICE_URL, CHAT)
    assert update["activity_id"] == PROMPT_ID
    assert "Linked this account" in _text(update["activity"])
    assert _buttons(update["activity"]) == []


async def test_a_prompt_that_cannot_be_replaced_is_logged_and_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, _, _ = _adapter(
        update_error=BotConnectorRefused("403", status=403, retry_after=None)
    )
    ref = await adapter.send_direct_prompt(PERSON, _prompt())

    with caplog.at_level(logging.WARNING):
        await adapter.settle_direct_prompt(ref, "Cancelled.")

    assert "Could not replace Teams prompt" in caplog.text
    assert "Cancelled." in caplog.text


async def test_a_reference_that_names_no_conversation_is_logged_and_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, connector, _ = _adapter()

    with caplog.at_level(logging.WARNING):
        await adapter.settle_direct_prompt("bare-message-id", "Cancelled.")

    assert connector.updates == []
    assert "names no conversation" in caplog.text
