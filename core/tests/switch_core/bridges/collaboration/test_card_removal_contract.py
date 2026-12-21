"""Shared `PlatformAdapter.remove_publication` contract across all five rich-card platforms.

Every adapter that implements `remove_publication` (Slack, Teams, Telegram,
Mattermost, Discord) must satisfy the same contract:
1. Delete the card at the platform-confirmed reference.
2. Raise `RemovalFailed` (preserving `__cause__`) on permanent refusal rather
   than logging and pretending success.
3. Treat "already gone" as success while logging `"already gone"` at WARNING.
4. Raise `RichContentThrottled` with the platform's `retry_after` when throttled.
5. Raise `RemovalFailed` without calling the platform on an unparseable/blank
   reference (for adapters that parse structured references).
6. Raise `RemovalFailed` when disconnected.
7. Declare the expected `removes_answered_cards` capability flag.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import discord
import pytest
from mattermostdriver.exceptions import NotEnoughPermissions, ResourceNotFound
from slack_sdk.errors import SlackApiError
from telegram.error import BadRequest, RetryAfter, TimedOut

from switch_core.bridges.collaboration.adapter import (
    PlatformAdapter,
    RemovalFailed,
    RichContentThrottled,
)
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    _publication_ref,
)
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorGone,
    BotConnectorRefused,
    BotConnectorThrottled,
    BotConnectorUnavailable,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)

from .slack_fakes import FakeResponse
from .test_discord_sdk_only import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_sdk_only import (
    GUILD_ID as DISCORD_GUILD_ID,
)
from .test_discord_sdk_only import (
    _guild_setup as _discord_guild_setup,
)
from .test_discord_sdk_only import (
    _http_error as _discord_http_error,
)
from .test_discord_sdk_only import (
    _Response as _DiscordResponse,
)
from .test_mattermost_sdk_only import (
    _adapter as _mm_adapter,
)
from .test_mattermost_sdk_only import (
    _http_error as _mm_http_error,
)
from .test_mattermost_sdk_only import (
    _posts as _mm_posts,
)
from .test_slack_adapter import _adapter as _slack_adapter
from .test_slack_adapter import _FakeWebClient as _SlackFakeWebClient
from .test_teams_adapter import _adapter as _teams_adapter
from .test_teams_sdk_only import (
    CHANNEL as TEAMS_CHANNEL,
)
from .test_teams_sdk_only import (
    ROOT as TEAMS_ROOT,
)
from .test_teams_sdk_only import (
    SERVICE_URL as TEAMS_SERVICE_URL,
)
from .test_teams_sdk_only import (
    _restart as _teams_restart,
)
from .test_teams_sdk_only import (
    _teams as _teams_setup,
)
from .test_telegram_adapter import (
    BOT_USERNAME as TG_BOT_USERNAME,
)
from .test_telegram_adapter import (
    CHAT_ID as TG_CHAT_ID,
)
from .test_telegram_adapter import (
    _adapter as _tg_adapter,
)
from .test_telegram_adapter import (
    _bot as _tg_bot,
)


@dataclass(frozen=True)
class RemovalHarness:
    name: str
    adapter_cls: type[PlatformAdapter]
    removes_answered_cards: bool
    channel: str
    card_ref: str
    build_ok: Callable[[], tuple[Any, Callable[[], None]]]
    build_refused: Callable[[], tuple[Any, type[BaseException], str | None]]
    build_gone: Callable[[], Any]
    build_throttled: Callable[[], tuple[Any, float, type[BaseException] | None]]
    build_disconnected: Callable[[], Any]
    bad_refs: tuple[str, ...] = ()
    build_bad_ref_check: Callable[[], tuple[Any, Callable[[], None]]] | None = None
    build_transient: Callable[[], Any] | None = None
    build_throttled_no_header: Callable[[], Any] | None = None
    throttled_no_header_raises: type[BaseException] = RichContentThrottled


# ── Slack harness ─────────────────────────────────────────────────────────────


class _SlackRefusingClient(_SlackFakeWebClient):
    def __init__(self, error: str, headers: dict[str, str] | None = None) -> None:
        super().__init__()
        self._error = error
        self._headers = headers

    async def chat_delete(self, **kwargs: Any) -> dict[str, bool]:
        self.deletes.append(kwargs)
        raise SlackApiError(
            "no", FakeResponse({"error": self._error}, headers=self._headers)
        )


def _slack_connected(client: Any) -> SlackAdapter:
    adapter = _slack_adapter()
    adapter._web_client = client
    return adapter


def _slack_ok() -> tuple[SlackAdapter, Callable[[], None]]:
    client = _SlackFakeWebClient()
    adapter = _slack_connected(client)

    def _assert() -> None:
        assert client.deletes == [{"channel": "C123", "ts": "999.9"}]

    return adapter, _assert


def _slack_bad_ref() -> tuple[SlackAdapter, Callable[[], None]]:
    client = _SlackFakeWebClient()
    adapter = _slack_connected(client)

    def _assert() -> None:
        assert client.deletes == []

    return adapter, _assert


SLACK_HARNESS = RemovalHarness(
    name="slack",
    adapter_cls=SlackAdapter,
    removes_answered_cards=True,
    channel="C123",
    card_ref="C123:999.9",
    build_ok=_slack_ok,
    build_refused=lambda: (
        _slack_connected(_SlackRefusingClient("cant_delete_message")),
        SlackApiError,
        "cant_delete_message",
    ),
    build_gone=lambda: _slack_connected(_SlackRefusingClient("message_not_found")),
    build_throttled=lambda: (
        _slack_connected(_SlackRefusingClient("ratelimited", {"Retry-After": "31"})),
        31,
        SlackApiError,
    ),
    build_disconnected=_slack_adapter,
    bad_refs=("nonsense",),
    build_bad_ref_check=_slack_bad_ref,
    build_throttled_no_header=lambda: _slack_connected(
        _SlackRefusingClient("ratelimited")
    ),
    throttled_no_header_raises=RichContentThrottled,
)


# ── Teams harness ─────────────────────────────────────────────────────────────

_TEAMS_CONVERSATION = f"{TEAMS_CHANNEL};messageid={TEAMS_ROOT}"
_TEAMS_CARD = _publication_ref(TEAMS_SERVICE_URL, _TEAMS_CONVERSATION, "card-1")


def _teams_ok() -> tuple[TeamsAdapter, Callable[[], None]]:
    adapter, connector = _teams_setup()
    _teams_restart(adapter)

    def _assert() -> None:
        assert connector.deletes == [
            {
                "conversation_id": _TEAMS_CONVERSATION,
                "activity_id": "card-1",
                "service_url": TEAMS_SERVICE_URL,
            }
        ]

    return adapter, _assert


def _teams_with_error(err: BaseException) -> TeamsAdapter:
    adapter, connector = _teams_setup()
    connector.fail_delete = err
    return adapter


TEAMS_HARNESS = RemovalHarness(
    name="teams",
    adapter_cls=TeamsAdapter,
    removes_answered_cards=True,
    channel=TEAMS_CHANNEL,
    card_ref=_TEAMS_CARD,
    build_ok=_teams_ok,
    build_refused=lambda: (
        _teams_with_error(BotConnectorRefused("no", status=403, retry_after=None)),
        BotConnectorRefused,
        None,
    ),
    build_gone=lambda: _teams_with_error(
        BotConnectorGone("gone", status=404, retry_after=None)
    ),
    build_throttled=lambda: (
        _teams_with_error(BotConnectorThrottled("slow", status=429, retry_after=12.0)),
        12.0,
        None,
    ),
    build_disconnected=_teams_adapter,
    build_transient=lambda: _teams_with_error(
        BotConnectorUnavailable("timeout", status=None, retry_after=None)
    ),
    build_throttled_no_header=lambda: _teams_with_error(
        BotConnectorThrottled("slow", status=429, retry_after=None)
    ),
    throttled_no_header_raises=RemovalFailed,
)


# ── Telegram harness ──────────────────────────────────────────────────────────

_TG_CARD_ID = 777
_TG_CARD = f"{TG_CHAT_ID}:{_TG_CARD_ID}"
_TG_TOO_OLD = "Bad Request: message can't be deleted for everyone"
_TG_NOT_THERE = "Bad Request: message to delete not found"


def _tg_ok() -> tuple[TelegramAdapter, Callable[[], None]]:
    adapter = _tg_adapter()

    def _assert() -> None:
        assert _tg_bot(adapter).deletes == [
            {"chat_id": TG_CHAT_ID, "message_id": _TG_CARD_ID}
        ]

    return adapter, _assert


def _tg_with_error(err: BaseException) -> TelegramAdapter:
    adapter = _tg_adapter()
    _tg_bot(adapter).delete_error = err
    return adapter


def _tg_bad_ref() -> tuple[TelegramAdapter, Callable[[], None]]:
    adapter = _tg_adapter()

    def _assert() -> None:
        assert _tg_bot(adapter).deletes == []

    return adapter, _assert


TELEGRAM_HARNESS = RemovalHarness(
    name="telegram",
    adapter_cls=TelegramAdapter,
    removes_answered_cards=True,
    channel="@handle-that-moved",
    card_ref=_TG_CARD,
    build_ok=_tg_ok,
    build_refused=lambda: (_tg_with_error(BadRequest(_TG_TOO_OLD)), BadRequest, None),
    build_gone=lambda: _tg_with_error(BadRequest(_TG_NOT_THERE)),
    build_throttled=lambda: (_tg_with_error(RetryAfter(31)), 31, None),
    build_disconnected=lambda: TelegramAdapter(
        config=TelegramConnectionConfig(bot_token="token", bot_username=TG_BOT_USERNAME)
    ),
    bad_refs=("nonsense", f"{TG_CHAT_ID}:", ":777", f"{TG_CHAT_ID}:abc"),
    build_bad_ref_check=_tg_bad_ref,
    build_transient=lambda: _tg_with_error(TimedOut()),
)


# ── Mattermost harness ────────────────────────────────────────────────────────


def _mm_ok() -> tuple[MattermostAdapter, Callable[[], None]]:
    adapter = _mm_adapter("worker")

    def _assert() -> None:
        assert _mm_posts(adapter).deleted == ["post-card"]
        assert _mm_posts(adapter).deleted_by == ["admin"]

    return adapter, _assert


def _mm_with_error(err: BaseException) -> MattermostAdapter:
    adapter = _mm_adapter()
    _mm_posts(adapter).delete_error = err
    return adapter


def _mm_bad_ref() -> tuple[MattermostAdapter, Callable[[], None]]:
    adapter = _mm_adapter()

    def _assert() -> None:
        assert _mm_posts(adapter).deleted == []

    return adapter, _assert


MATTERMOST_HARNESS = RemovalHarness(
    name="mattermost",
    adapter_cls=MattermostAdapter,
    removes_answered_cards=False,
    channel="chan-1",
    card_ref="post-card",
    build_ok=_mm_ok,
    build_refused=lambda: (
        _mm_with_error(NotEnoughPermissions("403")),
        NotEnoughPermissions,
        None,
    ),
    build_gone=lambda: _mm_with_error(ResourceNotFound("404")),
    build_throttled=lambda: (
        _mm_with_error(_mm_http_error(429, **{"Retry-After": "17"})),
        17,
        None,
    ),
    build_disconnected=lambda: MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    ),
    bad_refs=("", "   "),
    build_bad_ref_check=_mm_bad_ref,
    build_transient=lambda: _mm_with_error(_mm_http_error(503)),
    build_throttled_no_header=lambda: _mm_with_error(_mm_http_error(429)),
    throttled_no_header_raises=RichContentThrottled,
)


# ── Discord harness ───────────────────────────────────────────────────────────

_DISCORD_CARD_ID = 9999
_DISCORD_CARD = f"{DISCORD_CHANNEL_ID}:{_DISCORD_CARD_ID}"


def _discord_ok() -> tuple[DiscordAdapter, Callable[[], None]]:
    adapter, channel, _thread, publication = _discord_guild_setup()
    agents = channel.existing_webhooks[0]

    def _assert() -> None:
        assert publication.deletes == [{"message_id": _DISCORD_CARD_ID}]
        assert agents.deletes == []

    return adapter, _assert


def _discord_with_error(err: BaseException) -> DiscordAdapter:
    adapter, _channel, _thread, publication = _discord_guild_setup()
    publication.delete_error = err
    return adapter


def _discord_bad_ref() -> tuple[DiscordAdapter, Callable[[], None]]:
    adapter, channel, _thread, publication = _discord_guild_setup()
    looked_up: list[int] = []
    client = adapter._connection._client
    orig = client.get_channel  # type: ignore[union-attr]

    def _record(cid: int) -> Any:
        looked_up.append(cid)
        return orig(cid)

    client.get_channel = _record  # type: ignore[union-attr]

    def _assert() -> None:
        assert publication.deletes == []
        assert channel.deleted_ids == []
        assert looked_up == []

    return adapter, _assert


DISCORD_HARNESS = RemovalHarness(
    name="discord",
    adapter_cls=DiscordAdapter,
    removes_answered_cards=False,
    channel=str(DISCORD_CHANNEL_ID),
    card_ref=_DISCORD_CARD,
    build_ok=_discord_ok,
    build_refused=lambda: (
        _discord_with_error(_discord_http_error(403)),
        discord.HTTPException,
        None,
    ),
    build_gone=lambda: _discord_with_error(
        discord.NotFound(  # type: ignore[arg-type]
            _DiscordResponse(), {"code": 10008, "message": "Unknown Message"}
        )
    ),
    build_throttled=lambda: (
        _discord_with_error(_discord_http_error(429, headers={"Retry-After": "31"})),
        31,
        None,
    ),
    build_disconnected=lambda: DiscordAdapter(
        config=DiscordConnectionConfig(
            bot_token="token", guild_id=str(DISCORD_GUILD_ID)
        )
    ),
    bad_refs=("nonsense", f"{DISCORD_CHANNEL_ID}:", ":999", "abc:def"),
    build_bad_ref_check=_discord_bad_ref,
    build_transient=lambda: _discord_with_error(_discord_http_error(503)),
)


HARNESSES = (
    SLACK_HARNESS,
    TEAMS_HARNESS,
    TELEGRAM_HARNESS,
    MATTERMOST_HARNESS,
    DISCORD_HARNESS,
)


# ── Shared contract tests ─────────────────────────────────────────────────────


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_card_is_removed_at_confirmed_reference(h: RemovalHarness) -> None:
    adapter, assert_deleted = h.build_ok()
    await adapter.remove_publication(h.channel, h.card_ref)
    assert_deleted()


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_permanent_refusal_raises_removal_failed_with_cause(
    h: RemovalHarness,
) -> None:
    adapter, cause_cls, expected_substr = h.build_refused()
    with pytest.raises(RemovalFailed) as raised:
        await adapter.remove_publication(h.channel, h.card_ref)
    assert isinstance(raised.value.__cause__, cause_cls)
    if expected_substr is not None:
        assert expected_substr in str(raised.value)


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_already_gone_card_succeeds_and_logs_warning(
    h: RemovalHarness, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = h.build_gone()
    with caplog.at_level(logging.WARNING):
        await adapter.remove_publication(h.channel, h.card_ref)
    assert "already gone" in caplog.text


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_rate_limit_raises_throttled_with_retry_after(
    h: RemovalHarness,
) -> None:
    adapter, expected_retry, cause_cls = h.build_throttled()
    with pytest.raises(RichContentThrottled) as raised:
        await adapter.remove_publication(h.channel, h.card_ref)
    assert raised.value.retry_after == expected_retry
    if cause_cls is not None:
        assert isinstance(raised.value.__cause__, cause_cls)


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_disconnected_adapter_raises_removal_failed(h: RemovalHarness) -> None:
    adapter = h.build_disconnected()
    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(h.channel, h.card_ref)


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
def test_removes_answered_cards_capability_flag(h: RemovalHarness) -> None:
    assert h.adapter_cls.removes_answered_cards is h.removes_answered_cards


@pytest.mark.parametrize(
    "h", [h for h in HARNESSES if h.bad_refs], ids=lambda h: h.name
)
async def test_unparseable_reference_raises_without_calling_platform(
    h: RemovalHarness,
) -> None:
    assert h.build_bad_ref_check is not None
    adapter, assert_not_called = h.build_bad_ref_check()
    for bad_ref in h.bad_refs:
        with pytest.raises(RemovalFailed):
            await adapter.remove_publication(h.channel, bad_ref)
    assert_not_called()


@pytest.mark.parametrize(
    "h", [h for h in HARNESSES if h.build_transient is not None], ids=lambda h: h.name
)
async def test_transient_or_server_error_raises_removal_failed(
    h: RemovalHarness,
) -> None:
    assert h.build_transient is not None
    adapter = h.build_transient()
    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(h.channel, h.card_ref)


@pytest.mark.parametrize(
    "h",
    [h for h in HARNESSES if h.build_throttled_no_header is not None],
    ids=lambda h: h.name,
)
async def test_rate_limit_without_retry_after_header(h: RemovalHarness) -> None:
    assert h.build_throttled_no_header is not None
    adapter = h.build_throttled_no_header()
    with pytest.raises(h.throttled_no_header_raises) as raised:
        await adapter.remove_publication(h.channel, h.card_ref)
    if h.throttled_no_header_raises is RichContentThrottled:
        assert raised.value.retry_after > 0  # type: ignore[union-attr]


async def test_unimplemented_adapter_refuses_rather_than_pretends() -> None:
    class Unimplemented:
        remove_publication = PlatformAdapter.remove_publication

    assert getattr(Unimplemented(), "removes_answered_cards", False) is False
    with pytest.raises(RemovalFailed):
        await Unimplemented().remove_publication("C123", "C123:999.9")  # type: ignore[arg-type]
