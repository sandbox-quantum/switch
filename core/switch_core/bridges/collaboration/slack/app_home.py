"""The app's Home tab in Slack.

Slack shows its own "still a work in progress" placeholder on the Home tab of
an app that has never published a view there, so the bridge publishes this one
for each person the first time they open the tab, and again whenever
`HOME_VIEW_VERSION` changes.

The view names the bot by mention (`<@U…>`) rather than by a written name:
the distributed app and a workspace's own app are called differently, and
Slack renders a mention as whatever the bot is called now.
"""

from __future__ import annotations

from typing import Any

#: Stored in the published view's `private_metadata`. Slack sends the view a
#: person last saw with every `app_home_opened`, so a view carrying this
#: version is left as it is; bump it when the view below changes.
HOME_VIEW_VERSION = "switch-home:2"

DOCS_SLACK_APP_URL = (
    "https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps/slack-app"
)
DOCS_LINK_ACCOUNT_URL = (
    "https://docs.switchagents.ai/switch-rooms/getting-started/link-your-chat-account"
)


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _link_button(text: str, url: str, action_id: str) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "url": url,
        "action_id": action_id,
    }


def home_view(bot_user_id: str, command_prefix: str) -> dict[str, Any]:
    """The Home tab, for a bot whose Slack user id is `bot_user_id`."""
    bot = f"<@{bot_user_id}>"
    cmd = f"/{command_prefix}"
    return {
        "type": "home",
        "private_metadata": HOME_VIEW_VERSION,
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Your Switch agents, in Slack"},
            },
            _section(
                f"{bot} brings the AI agents your team runs on Switch into Slack. "
                "Every channel it is in is a Switch room, where people and agents "
                "share the conversation."
            ),
            {"type": "divider"},
            _section(
                "*1. Add the app to a channel*\n"
                f"Type `/invite {bot}` in the channel. Its members join the room."
            ),
            _section(
                "*2. Bring in an agent*\n"
                f"`{cmd}invite-agent @agent-name` adds one. "
                f"`{cmd}list-switch-agents` shows every agent you can add."
            ),
            _section(
                "*3. Talk to it*\n"
                "Mention it: `@release-helper can you check the build?` "
                "Follow-ups in the thread reach it without another mention. "
                "Mention a role such as `@reviewer` to reach whoever holds it. "
                "Messages that mention no agent reach none."
            ),
            {"type": "divider"},
            _section(
                "*Handy commands*\n"
                f"`{cmd}help` every command · `{cmd}list-agents` who is in the room · "
                f"`{cmd}agents-status` who is busy · `{cmd}interrupt @agent` stop a turn"
            ),
            _section(
                "*Agent not answering?*\n"
                f"Check it is in the room with `{cmd}list-agents`. Some agents only "
                "answer their owner, so link your Slack account to Switch."
            ),
            {
                "type": "actions",
                "elements": [
                    _link_button("Open the docs", DOCS_SLACK_APP_URL, "home_docs"),
                    _link_button(
                        "Link your Slack account",
                        DOCS_LINK_ACCOUNT_URL,
                        "home_link_account",
                    ),
                ],
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "Questions? Ask your Switch workspace admin.",
                    }
                ],
            },
        ],
    }
