"""A message over Teams' size limit is posted in parts, and a post Teams
refuses is raised as what it means for the room.

Teams refuses an activity over its size limit, and a long agent answer used to
be refused whole and logged, so the channel never saw it and nobody was told.
It is now split the way Slack and Telegram split theirs: each part measured
once built, re-split when it is still over or Teams answers 413, the later
parts following the first, and a refusal part way through said in the channel
and raised as `MessagePartlySent`. A refusal of the whole post becomes
`PlatformRefused` (the bridge then tells the room), a rate limit that outlasts
the wait becomes `TeamsStillThrottled` (the bridge posts it later), and
anything whose outcome is unknown is raised as it was.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import (
    CardRejectedError,
    MessagePartlySent,
    PlatformRefused,
    PlatformThrottled,
)
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.teams import adapter as teams_adapter
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
    TeamsStillThrottled,
)
from switch_core.bridges.collaboration.teams.cards import carry_table_headers
from switch_core.bridges.collaboration.teams.connector import (
    ACTIVITY_SIZE_LIMIT,
    ActivityTooLarge,
    BotConnectorNotInConversation,
    BotConnectorRefused,
    BotConnectorThrottled,
    BotConnectorUnavailable,
    activity_size,
    checked_payload,
)
from switch_core.ui_spec import parse_ui_spec

from .agent_senders import every_sender_an_agent

_CHANNEL = "19:abc@thread.tacv2"
_PRIVATE = "19:secret@thread.tacv2"
_CHAT = "19:group@thread.v2"


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Connector:
    """The Bot Connector as far as posting goes: refuses an activity over the
    size limit as the real client does, and raises whatever the test queued
    for each call, in turn."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.failures: list[Exception | None] = []

    def _take(self, activity: dict[str, Any]) -> str:
        checked_payload("A test post", activity)
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        return f"m{len(self.posts) + 1}"

    async def create_channel_thread(
        self,
        *,
        service_url: str,
        channel_id: str,
        tenant_id: str,
        activity: dict[str, Any],
    ) -> tuple[str, str]:
        msg_id = self._take(activity)
        self.posts.append({"to": None, "id": msg_id, "activity": activity})
        return f"{channel_id};messageid={msg_id}", msg_id

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        msg_id = self._take(activity)
        self.posts.append({"to": conversation_id, "id": msg_id, "activity": activity})
        return msg_id


class _Drawn(list[str]):
    """The text of each part as it was drawn, and of each that went out:
    what a reader gets, whatever the card around it looks like."""

    def __init__(self) -> None:
        super().__init__()
        self.by_activity: dict[int, str] = {}

    def sent(self, connector: _Connector) -> list[str]:
        return [self.by_activity[id(post["activity"])] for post in connector.posts]


def _adapter() -> tuple[TeamsAdapter, _Connector, _Drawn]:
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
    every_sender_an_agent(adapter)
    connector = _Connector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example"
    adapter._channel_type[_CHANNEL] = "channel_public"
    adapter._channel_type[_PRIVATE] = "channel_private"
    adapter._channel_names[_PRIVATE] = "launch-plans"
    adapter._channel_type[_CHAT] = "group"
    parts = _Drawn()
    draw = adapter._message_activity

    async def recording(sender_name: str, body: str, below: Any) -> dict[str, Any]:
        activity = await draw(sender_name, body, below)
        parts.append(body)
        parts.by_activity[id(activity)] = body
        return activity

    adapter._message_activity = recording  # type: ignore[method-assign]
    return adapter, connector, parts


def _long_body() -> str:
    """About 40,000 characters, with a code block the cuts land inside."""
    prose = [f"Line {n}: " + "words that wrap " * 4 for n in range(400)]
    code = ["```python", *[f"value_{n} = compute({n})" for n in range(600)], "```"]
    return "\n".join([*prose[:200], *code, *prose[200:]])


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []

    async def sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(teams_adapter.asyncio, "sleep", sleep)
    return waits


# ── Splitting ────────────────────────────────────────────────────────────────


def test_a_long_message_goes_out_in_parts_that_each_fit() -> None:
    adapter, connector, parts = _adapter()
    body = _long_body()

    ref = _run(adapter.send_message(_CHAT, "james", body))

    assert ref == "m1"
    assert len(connector.posts) == len(parts) > 1
    assert parts.sent(connector) == parts
    assert all(
        activity_size(post["activity"]) <= ACTIVITY_SIZE_LIMIT
        for post in connector.posts
    )
    # Nothing lost or reordered, and a code block cut in two is closed and
    # reopened rather than left torn.
    assert "\n".join(parts).replace("```\n```python\n", "") == body
    assert all(part.count("```") % 2 == 0 for part in parts)


def test_a_chat_gets_its_parts_one_after_another() -> None:
    adapter, connector, _parts = _adapter()

    _run(adapter.send_message(_CHAT, "james", _long_body()))

    assert {post["to"] for post in connector.posts} == {_CHAT}


def test_in_a_posts_channel_the_rest_go_in_the_post_the_first_opened() -> None:
    adapter, connector, _parts = _adapter()

    _run(adapter.send_message(_CHANNEL, "james", _long_body()))

    first, *rest = connector.posts
    assert first["to"] is None
    assert rest
    assert {post["to"] for post in rest} == {f"{_CHANNEL};messageid=m1"}


def test_in_a_posts_channel_a_named_thread_takes_every_part() -> None:
    adapter, connector, _parts = _adapter()

    _run(adapter.send_message(_CHANNEL, "james", _long_body(), "post-9"))

    assert {post["to"] for post in connector.posts} == {f"{_CHANNEL};messageid=post-9"}


def test_in_a_chat_layout_channel_the_parts_follow_each_other() -> None:
    # A stream, not a list of posts: the rest of an answer is not tucked into
    # a reply thread under its first part.
    adapter, connector, _parts = _adapter()
    adapter._channel_layouts[_CHANNEL] = "chat"

    _run(adapter.send_message(_CHANNEL, "james", _long_body()))

    assert len(connector.posts) > 1
    assert {post["to"] for post in connector.posts} == {None}


def test_a_reply_to_any_part_finds_the_message() -> None:
    adapter, connector, _parts = _adapter()

    ref = _run(adapter.send_message(_CHAT, "james", _long_body()))

    later = [post["id"] for post in connector.posts[1:]]
    assert adapter.take_further_refs(ref) == later
    # Taken once, by the bridge mapping the message.
    assert adapter.take_further_refs(ref) == []


def test_a_short_message_is_one_post_with_no_later_parts() -> None:
    adapter, connector, _parts = _adapter()

    ref = _run(adapter.send_message(_CHAT, "james", "hello"))

    assert [post["id"] for post in connector.posts] == [ref]
    assert adapter.take_further_refs(ref) == []


def test_a_part_drawn_over_the_limit_is_split_again_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Measured once built, so the first cut being too generous costs nothing:
    # nothing over the limit ever reaches Teams.
    monkeypatch.setattr(teams_adapter, "_PART_CHARS", 100_000)
    adapter, connector, parts = _adapter()
    body = "\n".join(f"line {n} " + "x" * 70 for n in range(600))

    _run(adapter.send_message(_CHAT, "james", body))

    assert len(connector.posts) > 1
    assert len(parts) > len(connector.posts)
    assert "\n".join(parts.sent(connector)) == body


def test_a_413_splits_the_part_again() -> None:
    adapter, connector, parts = _adapter()
    connector.failures = [
        ActivityTooLarge("413", status=413, retry_after=None, code="MessageSizeTooBig")
    ]
    body = "\n".join(f"line {n} " + "x" * 70 for n in range(80))

    ref = _run(adapter.send_message(_CHAT, "james", body))

    assert ref == "m1"
    assert len(connector.posts) > 1
    assert "\n".join(parts.sent(connector)) == body


def test_an_admin_notice_is_split_too() -> None:
    adapter, connector, _parts = _adapter()

    _run(adapter.admin_message(_CHAT, _long_body()))

    assert len(connector.posts) > 1
    assert all("text" in post["activity"] for post in connector.posts)


def test_the_summary_is_a_preview_not_the_body_again() -> None:
    # It only feeds a notification and a chat list, and carrying the whole
    # body a third time is what made a ten-thousand-character answer too big.
    adapter, connector, _parts = _adapter()
    adapter.prime_mention_targets({"alice": "aad-alice"})

    _run(
        adapter.send_message(
            _CHAT, "james", adapter.translate_outbound("@alice " + "word " * 500)
        )
    )

    summary = connector.posts[0]["activity"]["summary"]
    assert summary.startswith("james")
    assert summary.endswith("…")
    assert len(summary) <= len("james (AI agent): ") + 200
    assert "<at>" not in summary


# ── A refusal part way through ───────────────────────────────────────────────


def test_a_later_part_refused_is_said_and_the_rest_not_sent_again() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [
        None,
        BotConnectorRefused("400", status=400, retry_after=None, code="BadArgument"),
    ]

    with pytest.raises(MessagePartlySent) as raised:
        _run(adapter.send_message(_CHAT, "james", _long_body()))

    assert raised.value.first_ref == "m1"
    assert raised.value.delivered == 1
    notice = connector.posts[-1]["activity"]["text"]
    assert notice.startswith(f"⚠️ Only 1 of {raised.value.total} parts")
    assert "Switch room" in notice


# ── Rate limits ──────────────────────────────────────────────────────────────


def test_a_short_rate_limit_is_waited_out(no_waiting: list[float]) -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [
        BotConnectorThrottled("429", status=429, retry_after=1.5),
    ]

    ref = _run(adapter.send_message(_CHAT, "james", "hello"))

    assert ref == "m1"
    assert no_waiting == [1.5]


def test_a_rate_limit_that_outlasts_the_wait_hands_the_message_back(
    no_waiting: list[float],
) -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [
        BotConnectorThrottled("429", status=429, retry_after=20.0),
        BotConnectorThrottled("429", status=429, retry_after=20.0),
    ]

    with pytest.raises(TeamsStillThrottled) as raised:
        _run(adapter.send_message(_CHAT, "james", "hello"))

    # Posted later by the bridge, not dropped.
    assert isinstance(raised.value, PlatformThrottled)
    assert isinstance(raised.value, BotConnectorThrottled)
    assert raised.value.retry_after == 20.0
    assert no_waiting == [20.0]
    assert connector.posts == []


# ── A refusal of the whole post ──────────────────────────────────────────────


def _not_in_roster() -> BotConnectorNotInConversation:
    return BotConnectorNotInConversation(
        "403", status=403, retry_after=None, code="BotNotInConversationRoster"
    )


def test_a_private_channel_without_the_app_is_said_so_and_how_to_fix_it() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [_not_in_roster()]

    with pytest.raises(PlatformRefused) as raised:
        _run(adapter.send_message(_PRIVATE, "james", "hello"))

    assert raised.value.channel_reachable is False
    assert "hasn't been added to this private channel" in raised.value.reason
    assert "Manage channel > Apps" in raised.value.reason
    assert isinstance(raised.value.__cause__, BotConnectorNotInConversation)


def test_a_channel_without_the_app_is_listed_until_the_app_arrives() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [_not_in_roster()]
    with pytest.raises(PlatformRefused):
        _run(adapter.send_message(_PRIVATE, "james", "hello"))

    note = _run(adapter.attention())
    assert note is not None
    assert "launch-plans" in note
    assert "Manage channel > Apps" in note

    _run(
        adapter._dispatch_conversation_update(
            {
                "type": "conversationUpdate",
                "recipient": {"id": "28:app-123"},
                "membersAdded": [{"id": "28:app-123"}],
                "conversation": {"id": _PRIVATE, "conversationType": "channel"},
                "channelData": {"channel": {"id": _PRIVATE}},
            },
            _PRIVATE,
            None,
        )
    )
    assert _run(adapter.attention()) is None


def test_a_post_that_lands_clears_the_channel_from_the_list() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [_not_in_roster()]
    with pytest.raises(PlatformRefused):
        _run(adapter.send_message(_PRIVATE, "james", "hello"))

    _run(adapter.send_message(_PRIVATE, "james", "hello again"))

    assert _run(adapter.attention()) is None


def test_a_post_teams_refuses_for_what_it_is_gets_a_stand_in() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [
        BotConnectorRefused("400", status=400, retry_after=None, code="BadArgument")
    ]

    with pytest.raises(PlatformRefused) as raised:
        _run(adapter.send_message(_CHAT, "james", "hello"))

    assert raised.value.channel_reachable is True
    assert raised.value.reason == "Teams refused it (400 BadArgument)."


def test_a_part_too_large_however_it_is_split_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(teams_adapter, "_PART_CHARS_FLOOR", 10)
    adapter, connector, _parts = _adapter()
    connector.failures = [
        ActivityTooLarge("413", status=413, retry_after=None, code=None)
    ]

    with pytest.raises(PlatformRefused) as raised:
        _run(adapter.send_message(_CHAT, "james", "tiny"))

    assert raised.value.channel_reachable is True
    assert "too large" in raised.value.reason


def test_credentials_teams_no_longer_takes_are_not_a_refusal_of_the_post() -> None:
    # The whole bridge is affected, not this message: raised as it was.
    adapter, connector, _parts = _adapter()
    connector.failures = [BotConnectorRefused("401", status=401, retry_after=None)]

    with pytest.raises(BotConnectorRefused) as raised:
        _run(adapter.send_message(_CHAT, "james", "hello"))

    assert not isinstance(raised.value, PlatformRefused)


def test_an_answer_that_never_came_is_raised_as_it_was() -> None:
    # The post may exist, so it is neither refused nor posted again.
    adapter, connector, _parts = _adapter()
    connector.failures = [BotConnectorUnavailable("502", status=502, retry_after=None)]

    with pytest.raises(BotConnectorUnavailable):
        _run(adapter.send_message(_CHAT, "james", "hello"))


# ── Cards ────────────────────────────────────────────────────────────────────

_CARD = parse_ui_spec(
    {
        "root": "c",
        "elements": {"c": {"type": "Card", "props": {"title": "Status"}}},
    }
)


def test_a_card_in_a_channel_without_the_app_is_not_blamed_on_the_card() -> None:
    # Its text would be refused just the same, so it is raised as the post's
    # refusal and the room is not told the card was the problem.
    adapter, connector, _parts = _adapter()
    connector.failures = [_not_in_roster()]

    with pytest.raises(PlatformRefused):
        _run(
            adapter.send_ui_message(
                _PRIVATE, "james", _CARD, "Status", None, room_wide_mention=False
            )
        )


def test_a_card_teams_refuses_says_why_for_the_room() -> None:
    adapter, connector, _parts = _adapter()
    connector.failures = [
        BotConnectorRefused("400", status=400, retry_after=None, code="BadArgument")
    ]

    with pytest.raises(CardRejectedError) as raised:
        _run(
            adapter.send_ui_message(
                _CHAT, "james", _CARD, "Status", None, room_wide_mention=False
            )
        )

    assert str(raised.value) == "Teams refused the card (400 BadArgument)."


def test_a_table_split_across_parts_is_a_table_in_every_part() -> None:
    rows = "\n".join(f"| a{n} | b{n} |" for n in range(1200))
    parts = carry_table_headers(
        split_markdown(f"Intro\n\n| A | B |\n| --- | --- |\n{rows}\n\nAfter", 7000)
    )

    assert len(parts) > 1
    for part in parts[1:]:
        if part.lstrip().startswith("|"):
            assert part.startswith("| A | B |\n| --- | --- |\n")
    assert parts[-1].rstrip().endswith("After")


def test_a_table_inside_a_fence_is_not_given_a_header() -> None:
    rows = "\n".join(f"| a{n} | b{n} |" for n in range(1200))
    parts = carry_table_headers(
        split_markdown(f"```\n| A | B |\n| --- | --- |\n{rows}\n```", 7000)
    )

    assert len(parts) > 1
    for part in parts[1:]:
        assert not part.startswith("| A | B |")
