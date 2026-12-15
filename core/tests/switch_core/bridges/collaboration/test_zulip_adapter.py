"""The Zulip adapter's setup checks, refusals and sending, against `FakeZulip`."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    MessagePartlySent,
    PlatformAdapter,
    PlatformRefused,
    PlatformThrottled,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    ChannelNotUsable,
    OutboundAttachment,
)
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.bridges.collaboration.zulip import client
from switch_core.bridges.collaboration.zulip.adapter import (
    EDIT_CUT_MARKER,
    NEW_CONVERSATION_TOPIC,
    WILDCARD_MENTION_NOTE,
    ZulipAdapter,
    ZulipConnectionConfig,
    ZulipError,
    ZulipServerInfo,
    ZulipSetupCheck,
)
from switch_core.bridges.collaboration.zulip.client import zulip_error_in
from switch_core.bridges.collaboration.zulip.setup import CLIENT_CAPABILITIES, WRONG_KEY
from switch_core.outbound import GuardedAsyncClient, OutboundPolicy, OutboundURLRefused

from .session_fixtures import _item, _turn, open_request
from .zulip_fakes import (
    API_KEY,
    BOT_EMAIL,
    BOT_ID,
    CONFIG,
    SERVER,
    FakeZulip,
    Heard,
    error,
    form,
    html,
    make_adapter,
    ok,
    rate_limited,
    start,
)

PERSON = 9


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    return fake


async def _quiet(zulip: FakeZulip) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    return adapter, heard


# ── Config ───────────────────────────────────────────────────────────────────


def test_a_server_url_is_kept_as_its_lowercased_origin() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": " https://Zulip.Example.com/ "}
    )
    assert config.server_url == SERVER


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("http://localhost:9991", True),
        ("http://zulip.example.com", False),
        ("https://zulip.example.com/path", False),
        ("https://user:pw@zulip.example.com", False),
    ],
)
def test_only_an_https_origin_or_this_machine_is_accepted(
    url: str, accepted: bool
) -> None:
    if accepted:
        ZulipConnectionConfig.model_validate({**CONFIG, "server_url": url})
    else:
        with pytest.raises(ValidationError):
            ZulipConnectionConfig.model_validate({**CONFIG, "server_url": url})


def test_a_servers_port_is_kept() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": "https://zulip.example.com:8443"}
    )
    assert config.server_url == "https://zulip.example.com:8443"


def test_the_server_url_is_what_the_outbound_policy_checks() -> None:
    assert ZulipAdapter.outbound_urls(CONFIG) == [SERVER]


def test_the_claim_is_the_bot_on_its_organization() -> None:
    claim = ZulipAdapter.claimed_workspace(
        {**CONFIG, "bot_email": "Switch-Bot@zulip.example.com"}
    )
    assert claim == f"Zulip bot {BOT_EMAIL} on {SERVER}"
    assert API_KEY not in (claim or "")


def test_changing_the_address_or_the_bot_needs_the_key_again() -> None:
    current = dict(CONFIG)
    moved = ZulipAdapter.edit_needs_credentials(
        current, {"server_url": "https://other.example.com"}
    )
    assert moved is not None and "API key" in moved
    assert ZulipAdapter.edit_needs_credentials(
        current, {"bot_email": "other@zulip.example.com"}
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            current,
            {
                "server_url": "https://other.example.com",
                "api_key": "another-placeholder-key",
            },
        )
        is None
    )
    assert (
        ZulipAdapter.edit_needs_credentials(current, {"server_url": SERVER + "/"})
        is None
    )


async def test_a_running_bridge_takes_a_move_that_brings_the_same_key(
    zulip: FakeZulip,
) -> None:
    """The organization moved to a new address, the bot and its key stayed:
    the key was sent with the edit (`edit_needs_credentials`), so it goes
    only where the person sent it."""
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.check_config_edit(
            {**CONFIG, "server_url": "https://zulip.example.org"}
        )
    finally:
        await adapter.stop()


# ── Setup checks ─────────────────────────────────────────────────────────────


async def test_server_info_reads_the_organization_before_anyone_signs_in(
    zulip: FakeZulip,
) -> None:
    info = await ZulipAdapter.server_info(
        "https://zulip.example.com/", outbound_policy=OutboundPolicy.parse("")
    )
    assert info == ZulipServerInfo(
        realm_url=SERVER,
        realm_name="Example Org",
        zulip_version="12.0",
        feature_level=530,
        supported=True,
    )
    assert all(r.headers.get("authorization") is None for r in zulip.requests)


async def test_an_older_zulip_is_named_unsupported(zulip: FakeZulip) -> None:
    zulip.feature_level = 391
    zulip.version = "10.4"
    info = await ZulipAdapter.server_info(
        SERVER, outbound_policy=OutboundPolicy.parse("")
    )
    assert not info.supported


async def test_a_root_with_no_organization_is_refused(zulip: FakeZulip) -> None:
    zulip.on(
        "GET",
        "/api/v1/server_settings",
        lambda r: ok(zulip_version="12.0", zulip_feature_level=530),
    )
    with pytest.raises(BridgeCredentialError, match="no Zulip organization"):
        await ZulipAdapter.server_info(SERVER, outbound_policy=OutboundPolicy.parse(""))


async def test_a_site_that_is_not_zulip_is_refused(zulip: FakeZulip) -> None:
    zulip.on("GET", "/api/v1/server_settings", lambda r: html(200))
    with pytest.raises(BridgeCredentialError, match="doesn't answer as a Zulip"):
        await ZulipAdapter.server_info(SERVER, outbound_policy=OutboundPolicy.parse(""))


async def test_an_address_zulip_refuses_names_the_address_not_the_bot(
    zulip: FakeZulip,
) -> None:
    zulip.on(
        "GET",
        "/api/v1/server_settings",
        lambda r: error("BAD_REQUEST", "Invalid subdomain", status=400),
    )
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.server_info(SERVER, outbound_policy=OutboundPolicy.parse(""))
    assert str(refused.value) == (
        f"Zulip at {SERVER} answered: Invalid subdomain. Check the address: "
        "it's the site in the bot's zuliprc."
    )


async def test_check_setup_names_the_bot_its_owner_and_the_turn_mode(
    zulip: FakeZulip,
) -> None:
    check = await ZulipAdapter.check_setup(
        CONFIG, outbound_policy=OutboundPolicy.parse("")
    )
    assert check == ZulipSetupCheck(
        server=ZulipServerInfo(SERVER, "Example Org", "12.0", 530, True),
        bot_full_name="Switch",
        bot_email=BOT_EMAIL,
        owner_name="Bot Owner",
        turn_mode="live",
    )
    assert zulip.queues == {}


async def test_check_setup_reports_reactions_where_editing_is_limited(
    zulip: FakeZulip,
) -> None:
    zulip.realm["message_content_edit_limit_seconds"] = 600
    check = await ZulipAdapter.check_setup(
        CONFIG, outbound_policy=OutboundPolicy.parse("")
    )
    assert check.turn_mode == "reactions"


async def test_verification_refuses_an_older_zulip_in_the_setup_words(
    zulip: FakeZulip,
) -> None:
    zulip.feature_level = 300
    zulip.version = "10.4"
    for check in (ZulipAdapter.verify_credentials, ZulipAdapter.check_setup):
        with pytest.raises(BridgeCredentialError, match=r"10\.4.*11\.0 or newer"):
            await check(CONFIG, outbound_policy=OutboundPolicy.parse(""))


@pytest.mark.parametrize(
    ("me", "said"),
    [
        ({"is_bot": False}, "a person's credentials"),
        ({"bot_type": 3}, "outgoing webhook bot"),
        ({"bot_type": 2}, "incoming webhook bot"),
    ],
)
async def test_only_a_generic_bot_is_accepted(
    zulip: FakeZulip, me: dict[str, object], said: str
) -> None:
    zulip.users[BOT_ID].update(me)
    for check in (ZulipAdapter.verify_credentials, ZulipAdapter.check_setup):
        with pytest.raises(BridgeCredentialError, match=said):
            await check(CONFIG, outbound_policy=OutboundPolicy.parse(""))


async def test_an_alias_of_the_organization_is_refused(zulip: FakeZulip) -> None:
    zulip.realm_url = "https://org.zulip.example.com"
    with pytest.raises(BridgeCredentialError, match="org.zulip.example.com"):
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )


async def test_a_wrong_key_is_refused_with_what_to_do(zulip: FakeZulip) -> None:
    zulip.fail(
        "GET",
        "/api/v1/users/me",
        lambda: error("INVALID_API_KEY", "Invalid API key", status=401),
    )
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )
    assert str(refused.value) == WRONG_KEY


async def test_an_empty_key_is_refused_before_asking_zulip(zulip: FakeZulip) -> None:
    with pytest.raises(BridgeCredentialError, match="API key is missing"):
        await ZulipAdapter.check_setup(
            {**CONFIG, "api_key": "  "}, outbound_policy=OutboundPolicy.parse("")
        )
    assert zulip.requests == []


async def test_verification_refuses_a_server_the_policy_does_not_allow() -> None:
    with pytest.raises(BridgeCredentialError, match="may not connect"):
        await ZulipAdapter.verify_credentials(
            {**CONFIG, "server_url": "https://169.254.169.254"},
            outbound_policy=OutboundPolicy.parse(""),
        )


def test_the_api_client_is_held_to_the_outbound_policy() -> None:
    made = client.api_client(
        ZulipConnectionConfig.model_validate(CONFIG), OutboundPolicy.parse("")
    )
    assert isinstance(made, GuardedAsyncClient)


async def test_the_api_client_refuses_a_link_local_server() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": "https://169.254.169.254"}
    )
    async with client.api_client(config, OutboundPolicy.parse("")) as http:
        with pytest.raises(OutboundURLRefused):
            await http.get("/api/v1/users/me")


# ── Refusals ─────────────────────────────────────────────────────────────────


def _zulip(
    code: str, msg: str = "", *, status: int = 400, retry_after: float | None = None
) -> ZulipError:
    return ZulipError(code, msg, status=status, retry_after=retry_after)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (_zulip("RATE_LIMIT_HIT", status=429, retry_after=1.5), "transient"),
        (_zulip("NOT_JSON", status=502), "transient"),
        (_zulip("INVALID_API_KEY", status=401), "transient"),
        (_zulip("STREAM_DOES_NOT_EXIST"), "bounded"),
        (_zulip("BAD_REQUEST", "Not authorized to send to channel 'ops'"), "bounded"),
        (
            _zulip("BAD_REQUEST", "The time limit for editing this message has passed"),
            "permanent",
        ),
        (httpx.ConnectError("down"), "transient"),
    ],
)
def test_refusals_are_sorted_so_retries_make_sense(
    exc: BaseException, kind: str
) -> None:
    assert ZulipAdapter.classify_refusal(exc) == kind


def test_a_rich_content_failure_is_sorted_by_its_cause() -> None:
    failed = RichContentFailed("could not", text="x")
    failed.__cause__ = _zulip(
        "BAD_REQUEST", "The time limit for editing this message has passed"
    )
    assert ZulipAdapter.classify_refusal(failed) == "permanent"
    limited = RichContentFailed("could not", text="x")
    limited.__cause__ = _zulip("RATE_LIMIT_HIT", status=429, retry_after=2.0)
    assert ZulipAdapter.classify_refusal(limited) == "transient"


def test_failures_are_classified_from_their_types() -> None:
    assert (
        ZulipAdapter.classify_failure(_zulip("INVALID_API_KEY", status=401))
        == "auth_failed"
    )
    assert ZulipAdapter.classify_failure(_zulip("BAD_REQUEST")) == "platform_error"
    assert ZulipAdapter.classify_failure(httpx.ConnectError("down")) == "network"
    assert ZulipAdapter.classify_failure(ValueError()) is None


def test_a_rate_limit_carries_zulips_wait() -> None:
    found = zulip_error_in(_zulip("RATE_LIMIT_HIT", status=429, retry_after=0.25))
    assert found is not None and found.retry_after == 0.25


# ── Sending ──────────────────────────────────────────────────────────────────


async def test_an_agent_answers_in_its_threads_topic_under_its_name(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "can someone deploy?")
    adapter, _ = await _quiet(zulip)
    try:
        ref = await adapter.send_message(str(ops), "deployer", "on it", str(root))
    finally:
        await adapter.stop()
    sent = zulip.posted()[-1]
    assert sent["type"] == "stream" and sent["to"] == str(ops)
    assert sent["topic"] == "deploys"
    assert sent["content"] == "**deployer:** on it"
    assert sent["read_by_sender"] == "true"
    assert ref is not None and zulip.messages[int(ref)]["subject"] == "deploys"


async def test_a_reply_to_a_general_chat_message_stays_in_general_chat(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "", "anyone?")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "me", str(asked))
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == ""


async def test_a_post_outside_any_thread_starts_a_topic_named_by_its_first_line(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "# Deploy *done*\nall green")
        await adapter.send_message(str(ops), "deployer", "**")
    finally:
        await adapter.stop()
    assert [p["topic"] for p in zulip.posted()] == [
        "Deploy done",
        NEW_CONVERSATION_TOPIC,
    ]


@pytest.mark.parametrize(
    ("first_line", "topic"),
    [
        (
            "Hi! I'm the helper. While it's just you and me here, write and I'll answer.",
            "Hi! I'm the helper.",
        ),
        (
            "Deploy finished for all regions without problems and the dashboards are green",
            "Deploy finished for all regions without problems and the…",
        ),
        (
            "See e.g. the notes on how to set up the very long thing over here",
            "See e.g. the notes on how to set up the very long thing…",
        ),
    ],
)
async def test_a_long_first_line_names_its_topic_at_a_sentence_or_a_word(
    zulip: FakeZulip, first_line: str, topic: str
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", first_line)
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == topic


async def test_a_taken_topic_name_gets_a_number(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "Status", "old talk")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "Status")
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == "Status (2)"


async def test_a_channel_with_only_general_chat_gets_new_conversations_there(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", topics_policy="empty_topic_only")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "hello")
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == ""


async def test_a_reply_where_general_chat_is_forbidden_gets_a_topic(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "", "anyone?")
    zulip.streams[ops]["topics_policy"] = "disable_empty_topic"
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "Answer here", str(asked))
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == "Answer here"


async def test_a_topics_root_is_read_once(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "first")
    adapter, _ = await _quiet(zulip)
    try:
        for _ in range(3):
            await adapter.send_message(str(ops), "deployer", "again", str(root))
    finally:
        await adapter.stop()
    assert len(zulip.sent("GET", f"/api/v1/messages/{root}")) == 1


async def test_a_long_post_is_split_at_a_line_and_answers_with_its_first_part(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    zulip.realm["max_message_length"] = 60
    adapter, _ = await _quiet(zulip)
    adapter._message_limit = 60
    try:
        ref = await adapter.send_message(
            str(ops), "deployer", "a" * 30 + "\n" + "b" * 40
        )
    finally:
        await adapter.stop()
    contents = [p["content"] for p in zulip.posted()]
    assert len(contents) == 2 and contents[0].startswith("**deployer:**")
    assert ref is not None and zulip.messages[int(ref)]["content"] == contents[0]


async def test_a_turn_is_drawn_as_its_status_not_the_agents_words(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    items = [
        _item(kind="assistant-message", title="", text="Here is my long answer."),
        _item(
            itemId="tool-1",
            kind="tool-activity",
            status="in-progress",
            title="Reading the logs",
        ),
    ]
    try:
        await adapter.post_rich(
            str(ops), "deployer", TurnActivity(items, _turn("running"))
        )
    finally:
        await adapter.stop()
    content = zulip.posted()[-1]["content"]
    assert content.startswith("**deployer:**")
    assert "Reading the logs" in content
    assert "Here is my long answer." not in content


async def test_an_attention_post_mentions_whoever_it_is_for_and_a_redraw_does_not(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    failed = TurnActivity(
        [],
        _turn("error"),
        notify_external_id=str(PERSON),
        error_summary="The agent stopped with an error.",
    )
    try:
        ref = await adapter.post_rich(str(ops), "deployer", failed)
        await adapter.update_rich(
            str(ops),
            "deployer",
            ref,
            TurnActivity([], _turn("error"), error_summary="Fixed, carrying on."),
            None,
        )
    finally:
        await adapter.stop()
    posted = zulip.posted()[-1]["content"]
    assert posted.startswith(f"**deployer:** @**|{PERSON}** ⚠️")
    assert "@**|" not in zulip.messages[int(ref)]["content"]


async def test_a_card_mentions_whoever_it_asks_as_text_and_as_a_poll(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    reference = RequestReference(token="tok-1", handle="R7")
    try:
        await adapter.post_rich(
            str(ops),
            "deployer",
            RequestCard(
                open_request(),
                reference,
                notify_external_id=str(PERSON),
                unavailable_reason="The agent's computer is offline.",
            ),
        )
        await adapter.post_rich(
            str(ops),
            "deployer",
            RequestCard(open_request(), reference, notify_external_id=str(PERSON)),
        )
    finally:
        await adapter.stop()
    text_card, detail, poll = (p["content"] for p in zulip.posted())
    assert text_card.startswith(f"**deployer:** @**|{PERSON}**\n")
    assert detail.startswith(f"**deployer:** @**|{PERSON}**\n")
    assert poll.startswith("/poll")


async def test_an_edit_to_what_a_message_already_says_is_skipped(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        ref = await adapter.send_message(str(ops), "deployer", "first")
        assert ref is not None
        for text in ("second", "second", "third", "third"):
            await adapter.update_message(str(ops), ref, text)
    finally:
        await adapter.stop()
    edits = [form(r)["content"] for r in zulip.sent("PATCH", f"/api/v1/messages/{ref}")]
    assert edits == ["second", "third"]


async def test_a_code_block_split_across_parts_is_closed_and_reopened(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    adapter._message_limit = 80
    code = "\n".join(f"line_{n} = {n}" for n in range(12))
    try:
        await adapter.send_message(str(ops), "deployer", f"```python\n{code}\n```")
    finally:
        await adapter.stop()
    contents = [p["content"] for p in zulip.posted()]
    assert len(contents) > 1
    for part in contents:
        assert len(part) <= 80
        assert part.count("```") == 2
    assert all(part.split("\n")[0] == "```python" for part in contents[1:])


@pytest.mark.parametrize(
    "content",
    [
        "## Status\nall green",
        "| a | b |\n|---|---|\n| 1 | 2 |",
        "- one\n- two",
        "1. one\n2. two",
        "> quoted",
        "```\ncode\n```",
        "    indented code",
    ],
)
async def test_a_post_that_opens_with_a_block_puts_the_name_on_a_line_of_its_own(
    zulip: FakeZulip, content: str
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", content)
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["content"] == f"**deployer:**\n\n{content}"


@pytest.mark.parametrize(
    "content", ["on it", "#123 is fixed", "-1 is the answer", "2026 was a year"]
)
async def test_a_post_that_opens_with_prose_keeps_the_name_on_its_line(
    zulip: FakeZulip, content: str
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", content)
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["content"] == f"**deployer:** {content}"


async def test_a_refusal_part_way_through_a_long_post_says_so_and_raises(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    adapter._message_limit = 60
    calls = 0

    async def second_refused(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 2:
            return error("BAD_REQUEST", "nope")
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", second_refused)
    try:
        with pytest.raises(MessagePartlySent) as raised:
            await adapter.send_message(str(ops), "deployer", "a" * 30 + "\n" + "b" * 40)
    finally:
        await adapter.stop()
    assert raised.value.delivered == 1
    assert "Only 1 of 2 parts" in zulip.posted()[-1]["content"]


async def test_a_rate_limit_longer_than_a_send_waits_is_handed_back(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail("POST", "/api/v1/messages", lambda: rate_limited(30.0))
    try:
        with pytest.raises(PlatformThrottled) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
    finally:
        await adapter.stop()
    assert raised.value.retry_after == 30.0


async def test_a_short_rate_limit_is_sat_out_once(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail("POST", "/api/v1/messages", lambda: rate_limited(0.01))
    try:
        assert await adapter.send_message(str(ops), "deployer", "hi", None)
    finally:
        await adapter.stop()


async def test_an_archived_channel_refuses_as_unreachable(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.streams[ops]["is_archived"] = True
    try:
        with pytest.raises(PlatformRefused) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
        assert not raised.value.channel_reachable
        assert ZulipAdapter.refused_as_gone(raised.value)
        assert await adapter.confirm_gone(str(ops), raised.value)
    finally:
        await adapter.stop()


async def test_a_public_channel_still_there_is_not_confirmed_gone(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        assert not await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
        assert not await adapter.confirm_gone("dm:9", _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()


async def test_a_private_channel_the_bot_left_is_confirmed_gone(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", private=True, bot_in=False)
    adapter, _ = await _quiet(zulip)
    try:
        assert await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()


async def test_another_refusal_is_told_to_the_room_in_zulips_words(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST", "/api/v1/messages", lambda: error("BAD_REQUEST", "Message too long")
    )
    try:
        with pytest.raises(PlatformRefused) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
    finally:
        await adapter.stop()
    assert raised.value.channel_reachable
    assert "Message too long" in raised.value.reason


async def test_a_mass_mention_notifies_nobody_unless_the_post_is_room_wide(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(str(ops), "deployer", "@**all** look", None)
        await adapter.send_message(
            str(ops), "deployer", "@**all** look", None, room_wide_mention=True
        )
    finally:
        await adapter.stop()
    quiet, loud = (p["content"] for p in zulip.posted())
    assert "@**all**" not in quiet and "@**all**" in loud


async def test_a_room_wide_post_pages_the_channel_and_is_named_by_its_words(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        body = adapter.render_room_wide_mention("@everyone deploy at noon")
        await adapter.send_message(
            str(ops), "deployer", body, None, room_wide_mention=True
        )
    finally:
        await adapter.stop()
    assert adapter.room_wide_mention_notifies
    posted = zulip.posted()[-1]
    assert posted["content"] == "**deployer:** @**all** deploy at noon"
    assert posted["topic"] == "deploy at noon"


async def test_a_room_wide_post_zulip_will_not_page_goes_out_saying_so(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error(
            "STREAM_WILDCARD_MENTION_NOT_ALLOWED",
            "You do not have permission to use channel wildcard mentions in this channel.",
        ),
    )
    try:
        body = adapter.render_room_wide_mention("@everyone deploy at noon")
        ref = await adapter.send_message(
            str(ops), "deployer", body, None, room_wide_mention=True
        )
    finally:
        await adapter.stop()
    content = zulip.posted()[-1]["content"]
    assert ref is not None
    assert content == f"**deployer:** deploy at noon\n\n{WILDCARD_MENTION_NOTE}"
    assert "refused the bot's mention of everyone" in caplog.text


async def test_a_wildcard_refusal_of_an_ordinary_post_is_raised(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error("STREAM_WILDCARD_MENTION_NOT_ALLOWED", "not allowed"),
    )
    try:
        with pytest.raises(PlatformRefused):
            await adapter.send_message(str(ops), "deployer", "hello", None)
    finally:
        await adapter.stop()


async def test_a_person_or_group_mention_an_agent_wrote_notifies_nobody(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_message(
            str(ops), "deployer", "ask @**Alice** and @*ops-team*", None
        )
    finally:
        await adapter.stop()
    content = zulip.posted()[-1]["content"]
    assert "@**Alice**" not in content and "@*ops-team*" not in content


async def test_an_agent_naming_a_person_switch_knows_notifies_them(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    adapter.prime_mention_targets({"Test Person": str(PERSON), "Test": "12"})
    try:
        await adapter.send_message(
            str(ops), "deployer", "@test person, the build is done", None
        )
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["content"] == (
        f"**deployer:** @**|{PERSON}**, the build is done"
    )


def test_only_a_known_persons_own_name_outside_code_becomes_a_mention() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    adapter.prime_mention_targets(
        {"Ann Lee": "5", "Alex Kim": "6", "alex kim": "7", "Bot": "bot-id"}
    )
    assert adapter._render_outbound("@Ann Lee and @Ann Leeds") == (
        "@**|5** and @Ann Leeds"
    )
    assert adapter._render_outbound("@Alex Kim, @Stranger and @Bot") == (
        "@Alex Kim, @Stranger and @Bot"
    )
    assert adapter._render_outbound("`@Ann Lee`\n> @Ann Lee\n```\n@Ann Lee\n```") == (
        "`@Ann Lee`\n> @Ann Lee\n```\n@Ann Lee\n```"
    )
    assert adapter._render_outbound("me@Ann Lee") == "me@Ann Lee"
    assert adapter._render_outbound("@**|5** @**|9** @**Ann Lee**") == (
        "@**|5** @​**|9** @​**Ann Lee**"
    )


def test_the_apps_own_mention_in_a_notice_still_reads_as_one() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    adapter._bot_name = "Switch"
    assert (
        adapter._render_outbound("tag @**Switch** or @**Bob**")
        == "tag @**Switch** or @​**Bob**"
    )


async def test_an_edit_and_a_delete_reach_the_message(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        ref = await adapter.send_message(str(ops), "deployer", "draft", None)
        assert ref is not None
        await adapter.update_message(str(ops), ref, "final")
        assert zulip.messages[int(ref)]["content"] == "final"
        await adapter.delete_message(str(ops), ref)
    finally:
        await adapter.stop()
    assert int(ref) not in zulip.messages


async def test_an_edit_too_long_for_one_message_is_cut_visibly(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    adapter._message_limit = 100
    try:
        ref = await adapter.send_message(str(ops), "deployer", "short", None)
        assert ref is not None
        await adapter.update_message(str(ops), ref, "x" * 500)
    finally:
        await adapter.stop()
    assert zulip.messages[int(ref)]["content"].endswith(EDIT_CUT_MARKER)


async def test_a_redraw_zulip_refuses_is_reported_and_a_throttle_handed_back(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    card = RequestCard(open_request(), RequestReference(token="tok-1", handle="R7"))
    try:
        ref = await adapter.send_message(str(ops), "deployer", "card", None)
        assert ref is not None
        zulip.fail(
            "PATCH",
            f"/api/v1/messages/{ref}",
            lambda: error(
                "BAD_REQUEST", "The time limit for editing this message has passed"
            ),
        )
        with pytest.raises(RichContentFailed) as refused:
            await adapter.update_rich(str(ops), "deployer", ref, card, None)
        assert ZulipAdapter.classify_refusal(refused.value) == "permanent"
        zulip.fail("PATCH", f"/api/v1/messages/{ref}", lambda: rate_limited(3.0))
        with pytest.raises(RichContentThrottled):
            await adapter.update_rich(str(ops), "deployer", ref, card, None)
    finally:
        await adapter.stop()


async def test_work_marks_are_the_eyes_reaction_and_a_mark_as_asked_is_fine(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "deploys", "go")
    adapter, _ = await _quiet(zulip)
    try:
        for on in (True, True, False, False):
            await adapter.mark_activity(
                str(ops), str(asked), agent_name="a", mark="working", on=on
            )
    finally:
        await adapter.stop()
    added = zulip.sent("POST", f"/api/v1/messages/{asked}/reactions")
    assert [form(r)["emoji_name"] for r in added] == ["eyes", "eyes"]
    assert not ZulipAdapter.supports_queue_reaction


async def test_a_mark_rate_limited_is_tried_again_and_a_refusal_is_for_good(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "deploys", "go")
    adapter, _ = await _quiet(zulip)
    try:
        zulip.fail(
            "POST", f"/api/v1/messages/{asked}/reactions", lambda: rate_limited(1.0)
        )
        with pytest.raises(ZulipError) as limited:
            await adapter.mark_activity(
                str(ops), str(asked), agent_name="a", mark="working", on=True
            )
        assert ZulipAdapter.classify_refusal(limited.value) == "transient"
        zulip.fail(
            "POST",
            f"/api/v1/messages/{asked}/reactions",
            lambda: error("BAD_REQUEST", "Invalid emoji name"),
        )
        with pytest.raises(ActivityMarkRefused):
            await adapter.mark_activity(
                str(ops), str(asked), agent_name="a", mark="working", on=True
            )
    finally:
        await adapter.stop()


async def test_a_card_press_is_not_marked_as_if_it_were_a_message(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        for on in (True, False):
            await adapter.mark_activity(
                str(ops),
                "sw_card#press:apple:9",
                agent_name="deployer",
                mark="working",
                on=on,
            )
    finally:
        await adapter.stop()
    assert not [r for r in zulip.requests if "reactions" in r.url.path]
    assert adapter._dead is None


async def test_a_card_press_is_neither_edited_nor_deleted_as_a_message(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        with pytest.raises(BridgeOperationError, match="not a Zulip message id"):
            await adapter.update_message(str(ops), "sw_card#press:apple:9", "x")
        with pytest.raises(BridgeOperationError, match="not a Zulip message id"):
            await adapter.delete_message(str(ops), "sw_card#press:apple:9")
    finally:
        await adapter.stop()
    assert not zulip.sent("PATCH", "/api/v1/messages/sw_card")
    assert adapter._dead is None


async def test_a_file_is_uploaded_and_posted_as_a_link(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_attachment(
            str(ops), "deployer", "log.txt", "text/plain", b"x", "the log"
        )
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["content"].endswith(
        "the log\n[log.txt](/user_uploads/1/ab/log.txt)"
    )


async def test_a_file_zulip_will_not_take_is_named_with_its_reason(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST", "/api/v1/user_uploads", lambda: error("BAD_REQUEST", "File too large")
    )
    try:
        await adapter.send_attachment(
            str(ops), "deployer", "big.bin", "application/octet-stream", b"x"
        )
    finally:
        await adapter.stop()
    assert "which Zulip would not take: File too large" in zulip.posted()[-1]["content"]


async def test_several_files_go_out_as_one_post_under_the_caption(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST",
        "/api/v1/user_uploads",
        lambda: error("BAD_REQUEST", "File too large"),
        when=lambda r: b'filename="big.bin"' in r.content,
    )
    files = [
        OutboundAttachment(filename="log.txt", mimetype="text/plain", data=b"x"),
        OutboundAttachment(
            filename="big.bin", mimetype="application/octet-stream", data=b"y"
        ),
        OutboundAttachment(filename="dot.png", mimetype="image/png", data=b"z"),
    ]
    try:
        await adapter.send_attachments(str(ops), "deployer", files, "the logs")
    finally:
        await adapter.stop()
    assert len(zulip.posted()) == 1
    assert zulip.posted()[0]["content"] == (
        "**deployer:** the logs\n"
        "[log.txt](/user_uploads/1/ab/log.txt)\n"
        "_sent big.bin, which Zulip would not take: File too large_\n"
        "[dot.png](/user_uploads/1/ab/dot.png)"
    )


async def test_a_file_posted_outside_any_thread_names_its_topic_after_the_file(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.send_attachment(
            str(ops), "deployer", "log.txt", "text/plain", b"x"
        )
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == "log.txt"


# ── Channels ─────────────────────────────────────────────────────────────────


async def test_a_new_room_never_adopts_an_existing_channel(zulip: FakeZulip) -> None:
    zulip.add_stream("ops", bot_in=False)
    adapter, _ = await _quiet(zulip)
    try:
        with pytest.raises(BridgeOperationError, match="already has a channel"):
            await adapter.create_channel("ops", "", channel_type="channel_private")
        created = await adapter.create_channel("new-room", "for things")
    finally:
        await adapter.stop()
    assert BOT_ID in zulip.streams[int(created.id)]["subscribers"]
    assert len(zulip.sent("POST", "/api/v1/users/me/subscriptions")) == 1


async def test_a_new_room_never_joins_an_archived_channel_of_its_name(
    zulip: FakeZulip,
) -> None:
    archived = zulip.add_stream("project-x", bot_in=False)
    zulip.streams[archived]["is_archived"] = True
    adapter, _ = await _quiet(zulip)
    try:
        with pytest.raises(BridgeOperationError, match="archived channel named"):
            await adapter.create_channel("Project-X", "")
    finally:
        await adapter.stop()
    assert zulip.sent("POST", "/api/v1/users/me/subscriptions") == []
    assert BOT_ID not in zulip.streams[archived]["subscribers"]


async def test_a_long_room_name_and_description_are_cut_to_what_zulip_takes(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _quiet(zulip)
    try:
        created = await adapter.create_channel(
            "x" * 70, "first line\nsecond line " + "d" * 1500
        )
    finally:
        await adapter.stop()
    assert created.name == "x" * 59 + "…"
    assert zulip.streams[int(created.id)]["name"] == created.name
    assert ZulipAdapter.channel_name_for(f"  {'x' * 70}  ") == created.name
    asked = json.loads(
        form(zulip.sent("POST", "/api/v1/users/me/subscriptions")[0])["subscriptions"]
    )
    description = asked[0]["description"]
    assert len(description) == 1024 and description.endswith("…")
    assert description.startswith("first line second line d")


async def test_a_channel_made_whose_id_zulip_wont_give_says_it_was_made(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _quiet(zulip)

    def made(name: str) -> bool:
        return any(s["name"] == name for s in zulip.streams.values())

    zulip.fail(
        "GET",
        "/api/v1/get_stream_id",
        lambda: html(502),
        times=2,
        when=lambda r: made("flaky"),
    )
    zulip.fail(
        "GET",
        "/api/v1/get_stream_id",
        lambda: error("BAD_REQUEST", "Invalid channel name 'lost'"),
        when=lambda r: made("lost"),
    )
    try:
        flaky = await adapter.create_channel("flaky", "")
        with pytest.raises(BridgeOperationError, match="made the channel 'lost'"):
            await adapter.create_channel("lost", "")
    finally:
        await adapter.stop()
    assert zulip.streams[int(flaky.id)]["name"] == "flaky"


async def test_a_room_binds_only_to_a_live_channel_the_bot_is_in(
    zulip: FakeZulip,
) -> None:
    joined = zulip.add_stream("ops")
    elsewhere = zulip.add_stream("elsewhere", bot_in=False)
    archived = zulip.add_stream("old")
    zulip.streams[archived]["is_archived"] = True
    adapter, _ = await _quiet(zulip)
    try:
        await adapter.check_channel_usable(str(joined))
        refusals = {}
        for channel_id in ("general", "404", str(archived), str(elsewhere)):
            with pytest.raises(ChannelNotUsable) as refused:
                await adapter.check_channel_usable(channel_id)
            refusals[channel_id] = str(refused.value)
        zulip.fail("GET", f"/api/v1/streams/{joined}", lambda: html(502), times=99)
        with pytest.raises(BridgeOperationError):
            await adapter.check_channel_usable(str(joined))
    finally:
        await adapter.stop()
    assert "not a Zulip channel id" in refusals["general"]
    assert "Invalid channel ID" in refusals["404"]
    assert "#old is archived" in refusals[str(archived)]
    assert "Subscribe the bot" in refusals[str(elsewhere)]
    assert BOT_ID not in zulip.streams[elsewhere]["subscribers"]


async def test_a_retired_channel_is_left_to_its_people(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops", members=(PERSON,))
    adapter, _ = await _quiet(zulip)
    try:
        outcome = await adapter.retire_channel(str(ops))
    finally:
        await adapter.stop()
    assert outcome.outcome == "left"
    assert zulip.streams[ops]["subscribers"] == {PERSON}


async def test_a_rooms_link_opens_its_channel_on_the_web(zulip: FakeZulip) -> None:
    adapter, _ = await _quiet(zulip)
    try:
        assert await adapter.channel_deeplink("6") == f"{SERVER}/#narrow/channel/6"
        assert await adapter.channel_web_url("6") == f"{SERVER}/#narrow/channel/6"
    finally:
        await adapter.stop()
    assert ZulipAdapter.docs_slug == "zulip"


async def test_a_buddy_chats_link_opens_the_persons_chat_with_the_bot(
    zulip: FakeZulip,
) -> None:
    unconfirmed = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    adapter, _ = await _quiet(zulip)
    try:
        link = await adapter.channel_deeplink(f"dm:{PERSON}")
        assert await adapter.channel_web_url(f"dm:{PERSON}") == link
    finally:
        await adapter.stop()
    assert link == f"{SERVER}/#narrow/dm/{PERSON},{BOT_ID}-dm"
    assert await unconfirmed.channel_deeplink(f"dm:{PERSON}") is None


async def test_people_are_added_by_user_id_and_those_refused_are_named(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        left_out = await adapter.add_users_to_channel(
            str(ops), ["a", "b"], [str(PERSON), "404"]
        )
    finally:
        await adapter.stop()
    assert left_out == ["404"]
    assert PERSON in zulip.streams[ops]["subscribers"]


async def test_a_timeout_adding_one_person_leaves_out_only_them(
    zulip: FakeZulip,
) -> None:
    zulip.add_user(11, "Other Person")
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)

    def timed_out() -> httpx.Response:
        raise httpx.ReadTimeout("Zulip took too long")

    zulip.fail(
        "POST",
        "/api/v1/users/me/subscriptions",
        timed_out,
        when=lambda r: form(r).get("principals") == f"[{PERSON}]",
    )
    try:
        left_out = await adapter.add_users_to_channel(
            str(ops), ["a", "b"], [str(PERSON), "11"]
        )
    finally:
        await adapter.stop()
    assert left_out == [str(PERSON)]
    assert 11 in zulip.streams[ops]["subscribers"]


async def test_a_channels_members_are_its_people(zulip: FakeZulip) -> None:
    zulip.add_user(11, "Other Bot", is_bot=True, bot_type=1)
    ops = zulip.add_stream("ops", members=(PERSON, 11))
    adapter, _ = await _quiet(zulip)
    try:
        members = await adapter.list_channel_members(str(ops))
        assert await adapter.list_channel_members("dm:9") is None
    finally:
        await adapter.stop()
    assert members is not None and members.complete
    assert members.members == {str(PERSON): "Test Person"}
    assert adapter.can_list_channel_members(str(ops), "channel_public")
    assert not adapter.can_list_channel_members("dm:9", "lobby")


async def test_people_are_found_by_part_of_their_name(zulip: FakeZulip) -> None:
    zulip.add_user(12, "Gone Person")
    zulip.users[12]["is_active"] = False
    adapter, _ = await _quiet(zulip)
    try:
        found = await adapter.search_directory_users("PERSON")
        assert await adapter.search_directory_users("  ") == []
    finally:
        await adapter.stop()
    assert [u.external_user_id for u in found] == [str(PERSON)]
    assert all(u.email is None for u in found)


async def test_the_api_is_not_called_before_start() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    with pytest.raises(RuntimeError):
        await adapter.send_message("1", "a", "hi", None)


def test_the_four_edit_dependent_flags_stay_off() -> None:
    for flag in (
        "redraws_for_elapsed_time",
        "removes_finished_status",
        "removes_cleared_attention",
        "removes_answered_cards",
    ):
        assert not getattr(ZulipAdapter, flag, False)
    assert ZulipAdapter.separate_attention_slot
    assert ZulipAdapter.broadcasts_thread_replies
    assert issubclass(ZulipAdapter, PlatformAdapter)


def test_the_register_capabilities_are_what_zulip_needs() -> None:
    assert json.loads(json.dumps(CLIENT_CAPABILITIES)) == {
        "notification_settings_null": True,
        "empty_topic_name": True,
        "archived_channels": True,
        "bulk_message_deletion": True,
    }
