"""CHOO-2067 — an answer belongs under the question.

A Teams posts channel is a list of posts, not a stream of messages, so posting
at the channel root starts a new conversation. An agent whose reply named no
thread did exactly that: the question sat in one post and its answer appeared
as a fresh one below, reading as a non-sequitur.

These cases run with no Graph client, so they also pin the fallback: a channel
whose layout cannot be read is treated as a posts channel. The two layouts are
separated in `test_teams_channel_layout.py`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)

_CHANNEL = "19:abc@thread.tacv2"
_CHAT = "19:meeting_x@unq.gbl.spaces"


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Connector:
    def __init__(self) -> None:
        self.new_posts: list[str] = []
        self.replies: list[str] = []

    async def create_channel_thread(
        self,
        *,
        service_url: str,
        channel_id: str,
        tenant_id: str,
        activity: dict[str, Any],
    ) -> tuple[str, str]:
        self.new_posts.append(channel_id)
        return f"{channel_id};messageid=msg-new", "msg-new"

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.replies.append(conversation_id)
        return "msg-reply"


def _adapter() -> tuple[TeamsAdapter, _Connector]:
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
    connector = _Connector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example"
    adapter._channel_type[_CHANNEL] = "channel_public"
    adapter._channel_type[_CHAT] = "group"
    return adapter, connector


async def _seen(adapter: TeamsAdapter, *, root_id: str | None, ref: str) -> None:
    """Put an inbound channel message through the shared delivery path."""
    adapter._on_message = None  # type: ignore[assignment]
    adapter._on_command = None  # type: ignore[assignment]
    await adapter._deliver(
        channel_id=_CHANNEL,
        channel_type="channel_public",
        sender_id="aad-1",
        sender_name="alice",
        text="a question",
        message_ref=ref,
        root_id=root_id,
        channel_name="general",
        pending_files=[],
        attachment_failures=[],
        addressed=False,
    )


def test_a_reply_lands_in_the_post_the_question_was_asked_in() -> None:
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id=None, ref="post-1"))

    _run(adapter.send_message(_CHANNEL, "james", "an answer"))

    assert connector.new_posts == []
    assert connector.replies == [f"{_CHANNEL};messageid=post-1"]


def test_a_reply_inside_an_existing_post_uses_that_post_not_the_message() -> None:
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id="post-1", ref="msg-7"))

    _run(adapter.send_message(_CHANNEL, "james", "an answer"))

    assert connector.replies == [f"{_CHANNEL};messageid=post-1"]


def test_an_explicit_thread_still_wins() -> None:
    # A caller that named a thread knows better than the last thing we saw.
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id=None, ref="post-1"))

    _run(adapter.send_message(_CHANNEL, "james", "an answer", "post-9"))

    assert connector.replies == [f"{_CHANNEL};messageid=post-9"]


def test_with_nothing_seen_yet_a_new_post_is_still_opened() -> None:
    # An agent speaking first in a channel has nothing to answer under, and
    # must not be silenced for it.
    adapter, connector = _adapter()

    _run(adapter.send_message(_CHANNEL, "james", "good morning"))

    assert connector.new_posts == [_CHANNEL]
    assert connector.replies == []


def test_group_chats_are_left_alone() -> None:
    # A group chat is a stream, not a list of posts — there is nothing to be
    # wrong about, and forcing a thread would be the wrong shape.
    adapter, connector = _adapter()

    _run(adapter.send_message(_CHAT, "james", "hello"))

    assert connector.new_posts == []
    assert connector.replies == [_CHAT]


def test_the_post_follows_the_conversation_as_it_moves() -> None:
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id=None, ref="post-1"))
    _run(adapter.send_message(_CHANNEL, "james", "first answer"))
    _run(_seen(adapter, root_id=None, ref="post-2"))
    _run(adapter.send_message(_CHANNEL, "james", "second answer"))

    assert connector.replies == [
        f"{_CHANNEL};messageid=post-1",
        f"{_CHANNEL};messageid=post-2",
    ]


def test_an_agent_speaking_first_keeps_its_own_post() -> None:
    # Nothing to answer under, so the first message opens a post — but the
    # second must join it. Otherwise an agent greeting itself into a channel
    # produces a column of one-line posts, which is what it did.
    adapter, connector = _adapter()

    _run(adapter.send_message(_CHANNEL, "james", "Hi! I'm here and connected."))
    _run(adapter.send_message(_CHANNEL, "james", "What can I help with?"))

    assert connector.new_posts == [_CHANNEL]
    assert connector.replies == [f"{_CHANNEL};messageid=msg-new"]


def test_an_admin_notice_joins_the_conversation_too() -> None:
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id=None, ref="post-1"))

    _run(adapter.admin_message(_CHANNEL, "Added james to this room."))

    assert connector.new_posts == []
    assert connector.replies == [f"{_CHANNEL};messageid=post-1"]


def test_an_inbound_message_still_wins_over_the_agents_own_post() -> None:
    # Someone asking a new question moves the conversation; the agent should
    # follow them rather than keep talking in the post it opened earlier.
    adapter, connector = _adapter()
    _run(adapter.send_message(_CHANNEL, "james", "good morning"))
    _run(_seen(adapter, root_id=None, ref="post-2"))

    _run(adapter.send_message(_CHANNEL, "james", "answering you"))

    assert connector.replies == [f"{_CHANNEL};messageid=post-2"]


def test_a_group_chat_records_no_post() -> None:
    adapter, connector = _adapter()

    _run(adapter.send_message(_CHAT, "james", "hello"))
    _run(adapter.send_message(_CHAT, "james", "again"))

    assert connector.new_posts == []
    assert connector.replies == [_CHAT, _CHAT]


# ── A notice under a message Teams steered into a post ───────────────────────


def test_a_notice_under_a_steered_reply_goes_in_the_post_it_is_in() -> None:
    # The agent's answer had no thread in Switch, so Teams put it under the
    # question as a reply. Teams addresses a reply by its post, so a notice
    # under the answer goes into the question's post, not to a thread named
    # after a reply, which lands at the channel root or nowhere.
    adapter, connector = _adapter()
    _run(_seen(adapter, root_id=None, ref="post-1"))
    answer = _run(adapter.send_message(_CHANNEL, "james", "an answer"))

    _run(adapter.admin_message(_CHANNEL, "A Switch Trust note.", answer))

    assert connector.replies == [
        f"{_CHANNEL};messageid=post-1",
        f"{_CHANNEL};messageid=post-1",
    ]


def test_a_notice_under_a_post_the_agent_opened_goes_under_that_post() -> None:
    adapter, connector = _adapter()
    opened = _run(adapter.send_message(_CHANNEL, "james", "good morning"))

    _run(adapter.admin_message(_CHANNEL, "A Switch Trust note.", opened))

    assert connector.replies == [f"{_CHANNEL};messageid={opened}"]


def test_a_root_this_bridge_never_posted_is_taken_as_the_post() -> None:
    adapter, connector = _adapter()

    _run(adapter.admin_message(_CHANNEL, "A command's answer.", "post-7"))

    assert connector.replies == [f"{_CHANNEL};messageid=post-7"]


def test_a_steered_reply_in_a_group_chat_stays_flat() -> None:
    adapter, connector = _adapter()
    sent = _run(adapter.send_message(_CHAT, "james", "hello"))

    _run(adapter.admin_message(_CHAT, "A note.", sent))

    assert connector.replies == [_CHAT, _CHAT]


# ── A chat not heard from since a restart ────────────────────────────────────


def _fresh_adapter() -> tuple[TeamsAdapter, _Connector]:
    """As after a restart: no conversation's type learned yet."""
    adapter, connector = _adapter()
    adapter._channel_type.clear()
    return adapter, connector


def test_an_unknown_one_to_one_chat_is_posted_to_as_a_chat() -> None:
    adapter, connector = _fresh_adapter()

    _run(adapter.admin_message("a:1personalchat", "Added james.", "1733650000000"))

    assert connector.replies == ["a:1personalchat"]
    assert connector.new_posts == []


def test_an_unknown_group_chat_is_posted_to_as_a_chat() -> None:
    adapter, connector = _fresh_adapter()

    _run(adapter.send_message("19:abc@thread.v2", "james", "hello"))

    assert connector.replies == ["19:abc@thread.v2"]


def test_an_unknown_channel_is_still_a_channel() -> None:
    adapter, connector = _fresh_adapter()

    _run(adapter.admin_message(_CHANNEL, "Added james.", "post-1"))

    assert connector.replies == [f"{_CHANNEL};messageid=post-1"]


def test_a_chat_shaped_like_a_channel_is_known_from_its_room() -> None:
    # An older group chat can carry a channel-shaped id. Its room says what it
    # is, so it is posted to flat from the first message after a restart.
    adapter, connector = _fresh_adapter()
    chat = "19:legacy@thread.skype"
    _run(adapter.ensure_channel_subscriptions([(chat, "group")]))

    _run(adapter.admin_message(chat, "Alias set.", "1733650000000"))

    assert connector.replies == [chat]
