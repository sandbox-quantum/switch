"""An agent's request for its owner's approval tags the owner by their account
on the room's platform (`approver_in`), written `@handle`. Each platform turns
that into a mention it notifies on, both in the text a platform with no
buttons shows (`typed_text`, `requested_text`) and in the notice drawn with
Approve and Drop (`waiting_text`)."""

from __future__ import annotations

from typing import Any

from switch_core.agent_secrets.requests import requested_text
from switch_core.bridges.agent.agent_change_requests import typed_text, waiting_text
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.clients.agent_admin import ChangeRequest
from tests.switch_core.bridges.collaboration.test_discord_adapter import (
    _adapter as discord_adapter,
)
from tests.switch_core.bridges.collaboration.test_slack_agent_usergroups import (
    _adapter as slack_adapter,
)
from tests.switch_core.bridges.collaboration.test_teams_outbound_rendering import (
    _adapter as teams_adapter,
)
from tests.switch_core.bridges.collaboration.test_telegram_adapter import (
    _adapter as telegram_adapter,
)

REQUEST = ChangeRequest(
    requested_by_id="agent-planner",
    requested_by="planner",
    requested_by_label="planner",
    owner_id="user-ada",
    owner_name="Ada",
    agent_name="planner",
    agent_id="agent-planner",
    asks_to="change its own settings everywhere",
    fields=("model",),
    summary=("model `opus`",),
    before={},
)


def _texts(tag: str) -> list[str]:
    return [
        typed_text(REQUEST, tag),
        waiting_text(REQUEST, tag),
        requested_text("planner", tag),
    ]


def test_mattermost_keeps_the_handle_it_notifies_on() -> None:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mattermost.invalid",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )

    for text in _texts("@ada.mm"):
        assert "@ada.mm" in adapter.translate_outbound(text)


def test_slack_mentions_the_owner_by_their_user_id() -> None:
    adapter, _client = slack_adapter()
    adapter.prime_mention_targets({"ada.mm": "U0ADA"})

    for text in _texts("@ada.mm"):
        assert "<@U0ADA>" in adapter.translate_outbound(text)
    assert "Only <@U0ADA> can approve" in adapter._admin_card_text(
        waiting_text(REQUEST, "@ada.mm"), None
    )


def test_discord_mentions_the_owner_and_lets_the_mention_notify() -> None:
    adapter = discord_adapter()
    adapter._username_to_id["ada.mm"] = 555000000000000001

    for text in _texts("@ada.mm"):
        rendered = adapter.translate_outbound(text)
        assert "<@555000000000000001>" in rendered
        allowed: Any = adapter._mentions_allowed(rendered, everyone=False)
        assert [user.id for user in allowed.users] == [555000000000000001]


def test_teams_marks_the_owner_with_an_entity_that_pairs_with_it() -> None:
    adapter = teams_adapter(**{"ada.mm": "aad-ada"})

    for text in _texts("@ada.mm"):
        rendered = adapter.translate_outbound(text)
        assert "<at>ada.mm</at>" in rendered
        [entity] = adapter._mention_entities(rendered)
        assert entity["mentioned"]["id"] == "aad-ada"


def test_telegram_links_the_owner_so_they_are_notified() -> None:
    adapter = telegram_adapter()
    adapter._username_to_id["ada_mm"] = 42

    for text in _texts("@ada_mm"):
        assert '<a href="tg://user?id=42">@ada_mm</a>' in adapter.translate_outbound(
            text
        )
