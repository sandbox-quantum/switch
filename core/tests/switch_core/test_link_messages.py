"""What Switch sends a chat account while it is being linked, and how to take
a confirmed link back.

The prompt names nobody: the account may not be the requester's, and a
stranger must not learn their name or email. A link
confirmed by tapping a number ran no command, so "run `unlink-account`" with
no `/` or `!` was not something anyone could follow, least of all in the
read-only conversation the prompt arrived in."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.collaboration import link_prompts
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.discord.adapter import DiscordAdapter
from switch_core.bridges.collaboration.link_prompts import (
    DECLINED,
    _cancel,
    compose_prompt,
    declined_older,
)
from switch_core.bridges.collaboration.mattermost.adapter import MattermostAdapter
from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.bridges.collaboration.telegram.adapter import TelegramAdapter
from switch_core.chat_account_links import linked_notice, unlink_the_way_you_ran_this
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ExternalUser,
    ExternalUserClaim,
    ExternalUserLinkRequest,
    User,
)

NAME = "Mohammad Karzand"


class TestThePromptKeepsWhoIsAskingPrivate:
    """The account may belong to someone else, so the prompt carries nothing
    about the Switch user who started the link."""

    def test_says_only_that_someone_is_linking_and_how_to_answer(self) -> None:
        text = compose_prompt(
            platform="Slack",
            choices=[12, 42, 77],
            token="t",
            way_back=None,
        ).text

        assert text == (
            "Someone is linking this Slack account to a Switch account.\n\n"
            "If that's you, tap the number Switch is showing you to finish. If "
            "you didn't start this, tap **Not me** and nothing is linked."
        )

    def test_ends_with_the_way_back(self) -> None:
        text = compose_prompt(
            platform="Slack",
            choices=[12, 42, 77],
            token="t",
            way_back="Back to Switch: https://switch.example/settings/messaging-apps",
        ).text

        assert text.endswith(
            "Back to Switch: https://switch.example/settings/messaging-apps"
        )


class TestTheConfirmationSaysHowToUnlink:
    @pytest.mark.parametrize(
        ("adapter_cls", "command"),
        [
            (SlackAdapter, f"`/unlink-account {NAME}` anywhere in Slack"),
            (
                TelegramAdapter,
                f"`/unlink_account {NAME}` in a group the Switch bot is in",
            ),
            (DiscordAdapter, f"`/unlink-account user:{NAME}` in a server channel"),
            (MattermostAdapter, f"`!unlink-account {NAME}` in a Mattermost channel"),
            (
                TeamsAdapter,
                f"@mention the Switch app in a channel or chat it is in and add `unlink-account {NAME}`",
            ),
            (
                PlatformAdapter,
                f"`!unlink-account {NAME}` from this account in any channel",
            ),
        ],
        ids=lambda value: value.__name__ if isinstance(value, type) else "",
    )
    def test_after_a_tap_in_the_platforms_own_command_form(
        self, adapter_cls: type[PlatformAdapter], command: str
    ) -> None:
        text = linked_notice(
            "Acme",
            "mo",
            NAME,
            unlink=adapter_cls.unlink_account_instructions(NAME, {}),
        )

        assert f"to Switch user **{NAME}**. If that isn't you, " in text
        assert command in text
        assert text.endswith(".")

    def test_after_a_command_the_way_it_was_run(self) -> None:
        text = linked_notice(
            "Acme", "mo", NAME, unlink=unlink_the_way_you_ran_this(NAME, {})
        )

        assert text.endswith(
            f"If that isn't you, run `unlink-account {NAME}` the way you ran this command."
        )


class TestTheConfirmationNamesTheAccount:
    """A Telegram account without a username is stored under a handle Switch
    made up ("MM_42"); the confirmation names the person instead."""

    def test_by_the_name_the_adapter_gives_it(self) -> None:
        adapter = TelegramAdapter.__new__(TelegramAdapter)
        adapter._full_names = {42: "M M"}
        label = adapter.known_user_label("42", "MM_42")

        text = linked_notice(
            "Telegram",
            label.display_name,
            NAME,
            unlink=unlink_the_way_you_ran_this(NAME, {}),
        )

        assert text.startswith(
            f"✅ Linked this Telegram account (M M) to Switch user **{NAME}**."
        )
        assert "MM_42" not in text


class TestCancellingALinkPrompt:
    async def test_declining_with_an_older_link_deletes_the_request_and_releases_the_claim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(link_prompts, "record_audit_event", AsyncMock())
        session = AsyncMock()
        account = ExternalUser(
            id="ext-1",
            tenant_id=TENANT_ZERO_ID,
            bridge_id="bridge-1",
            external_user_id="U-ada",
            external_username="ada",
            client_id="client-1",
        )
        request = ExternalUserLinkRequest(
            tenant_id=TENANT_ZERO_ID,
            external_user_id=account.id,
            user_id="user-1",
            requested_by_user_id="user-1",
        )
        external_user_store = AsyncMock()
        external_user_store.get_claim.return_value = ExternalUserClaim(
            tenant_id=TENANT_ZERO_ID,
            external_user_id=account.id,
            user_id="user-1",
            verified_at=None,
        )
        user_store = AsyncMock()
        user_store.get.return_value = User(
            id="user-1", name="Ada", email="ada@test", role="user"
        )

        outcome = await _cancel(
            session,
            request=request,
            account=account,
            declined=True,
            external_user_store=external_user_store,
            user_store=user_store,
        )

        session.delete.assert_awaited_once_with(request)
        external_user_store.release.assert_awaited_once_with(
            session, account, "user-1"
        )
        session.commit.assert_awaited_once()
        assert outcome == declined_older("Ada")

    async def test_declining_without_an_older_link_deletes_only_the_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(link_prompts, "record_audit_event", AsyncMock())
        session = AsyncMock()
        account = ExternalUser(
            id="ext-1",
            tenant_id=TENANT_ZERO_ID,
            bridge_id="bridge-1",
            external_user_id="U-ada",
            external_username="ada",
            client_id="client-1",
        )
        request = ExternalUserLinkRequest(
            tenant_id=TENANT_ZERO_ID,
            external_user_id=account.id,
            user_id="user-1",
            requested_by_user_id="user-1",
        )
        external_user_store = AsyncMock()
        external_user_store.get_claim.return_value = None
        user_store = AsyncMock()

        outcome = await _cancel(
            session,
            request=request,
            account=account,
            declined=True,
            external_user_store=external_user_store,
            user_store=user_store,
        )

        session.delete.assert_awaited_once_with(request)
        external_user_store.release.assert_not_awaited()
        session.commit.assert_awaited_once()
        assert outcome == DECLINED
