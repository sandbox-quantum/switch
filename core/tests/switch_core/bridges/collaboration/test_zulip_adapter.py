"""The Zulip adapter's setup checks, refusals and sending, against `FakeZulip`."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import unicodedata
from collections.abc import Callable
from itertools import islice

import httpx
import hypothesis.strategies as st
import pytest
from hypothesis import given, settings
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
from switch_core.bridges.collaboration.error_kind import classify_bridge_error
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    ChannelNotUsable,
    OutboundAttachment,
)
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.bridges.collaboration.zulip import client
from switch_core.bridges.collaboration.zulip import text as ztext
from switch_core.bridges.collaboration.zulip.adapter import (
    EDIT_CUT_MARKER,
    KEY_NEEDED,
    MOVE_REFUSED,
    NEW_CONVERSATION_TOPIC,
    WILDCARD_MENTION_NOTE,
    ZulipAdapter,
    ZulipConnectionConfig,
    ZulipError,
    ZulipReactionsRateLimited,
    ZulipServerInfo,
    ZulipSetupCheck,
    _causes,
    _passing,
)
from switch_core.bridges.collaboration.zulip.client import zulip_error_in
from switch_core.bridges.collaboration.zulip.setup import (
    BOT_DEACTIVATED,
    CLIENT_CAPABILITIES,
    WRONG_KEY,
)
from switch_core.outbound import (
    GuardedAsyncClient,
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
)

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


@pytest.mark.parametrize(
    "url", ["https://chat..example.com", "https://xn--zz.example.com"]
)
async def test_an_address_that_is_no_host_name_is_refused_in_a_sentence(
    zulip: FakeZulip, url: str
) -> None:
    sentence = "The server URL's address isn't a valid host name."
    with pytest.raises(ValidationError, match=sentence):
        ZulipConnectionConfig.model_validate({**CONFIG, "server_url": url})
    with pytest.raises(BridgeCredentialError, match=sentence):
        await ZulipAdapter.server_info(url, outbound_policy=OutboundPolicy.parse(""))
    with pytest.raises(BridgeCredentialError, match=sentence):
        await ZulipAdapter.check_setup(
            {**CONFIG, "server_url": url}, outbound_policy=OutboundPolicy.parse("")
        )
    assert zulip.requests == []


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


def test_changing_the_bot_needs_the_key_again() -> None:
    current = dict(CONFIG)
    assert (
        ZulipAdapter.edit_needs_credentials(
            current, {"bot_email": "other@zulip.example.com"}
        )
        == KEY_NEEDED
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            current,
            {"bot_email": "other@zulip.example.com", "api_key": "another-placeholder"},
        )
        is None
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            current, {"bot_email": BOT_EMAIL.upper(), "server_url": SERVER}
        )
        is None
    )


@pytest.mark.parametrize(
    "server_url",
    [
        "https://zulip.example.org",
        "https://other.zulip.example.com",
        "https://zulip.example.com:8443",
        "http://localhost:9991",
    ],
)
def test_another_server_is_refused_even_with_the_key(server_url: str) -> None:
    """Zulip numbers users and channels per server, so the bridge's links and
    bindings would name others there: no edit moves a connection to another
    server, whether or not it brings the key, and it is refused before
    anything is sent there. Asked of the class, so a stopped bridge's edit
    is refused too."""
    current = dict(CONFIG)
    for changes in (
        {"server_url": server_url},
        {"server_url": server_url, "api_key": API_KEY},
        {"server_url": server_url, "bot_email": "other@x.example", "api_key": "k"},
    ):
        assert ZulipAdapter.edit_needs_credentials(current, changes) == MOVE_REFUSED


@pytest.mark.parametrize(
    "server_url", [SERVER + "/", " https://Zulip.Example.com ", "not a url"]
)
def test_the_same_server_however_written_is_no_move(server_url: str) -> None:
    """The same origin written another way is the same server; an address
    that is no origin at all is the config validation's to refuse."""
    assert (
        ZulipAdapter.edit_needs_credentials(dict(CONFIG), {"server_url": server_url})
        is None
    )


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
        "it's the one you open Zulip at."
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
        agent_bots_owner_name=None,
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


async def test_zulip_before_9_is_refused_for_its_version_not_its_address(
    zulip: FakeZulip,
) -> None:
    """Zulip before 9.0 gives its address as `realm_uri` only."""
    zulip.on(
        "GET",
        "/api/v1/server_settings",
        lambda r: ok(
            zulip_version="8.4",
            zulip_feature_level=237,
            realm_uri=SERVER,
            realm_name="Example Org",
        ),
    )
    info = await ZulipAdapter.server_info(
        SERVER, outbound_policy=OutboundPolicy.parse("")
    )
    assert info.realm_url == SERVER and not info.supported
    with pytest.raises(BridgeCredentialError, match=r"8\.4.*11\.0 or newer"):
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )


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


@pytest.mark.parametrize(
    ("code", "msg"),
    [
        ("UNAUTHORIZED", "Invalid API key"),
        ("UNAUTHORIZED", "Malformed API key"),
        ("INVALID_API_KEY", "Invalid API key"),
    ],
)
async def test_a_wrong_key_is_refused_with_what_to_do(
    zulip: FakeZulip, code: str, msg: str
) -> None:
    """Zulip answers a key it refuses with UNAUTHORIZED and its reason in
    words, as it answers every refusal of a bot's credentials."""
    zulip.fail("GET", "/api/v1/users/me", lambda: error(code, msg, status=401))
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )
    assert str(refused.value) == WRONG_KEY


@pytest.mark.parametrize(
    ("msg", "said"),
    [
        ("Account is deactivated", BOT_DEACTIVATED),
        (
            "This organization has been deactivated",
            f"The Zulip organization at {SERVER} is deactivated",
        ),
        (
            "Account is not associated with this subdomain",
            "another Zulip organization",
        ),
        (
            "This API is not available to incoming webhook bots.",
            "This bot is an incoming webhook bot",
        ),
        (
            "Missing authorization header for basic auth",
            "Missing authorization header for basic auth",
        ),
    ],
)
async def test_credentials_zulip_refuses_for_another_reason_are_not_a_wrong_key(
    zulip: FakeZulip, msg: str, said: str
) -> None:
    zulip.fail(
        "GET", "/api/v1/users/me", lambda: error("UNAUTHORIZED", msg, status=401)
    )
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )
    assert said in str(refused.value)
    assert str(refused.value) != WRONG_KEY


async def test_an_empty_key_is_refused_before_asking_zulip(zulip: FakeZulip) -> None:
    with pytest.raises(BridgeCredentialError, match="API key is missing"):
        await ZulipAdapter.check_setup(
            {**CONFIG, "api_key": "  "}, outbound_policy=OutboundPolicy.parse("")
        )
    assert zulip.requests == []


@pytest.mark.parametrize("pasted", [f"key={API_KEY}", f"  key = {API_KEY}\n"])
async def test_a_key_pasted_as_its_zuliprc_line_is_the_key(
    zulip: FakeZulip, pasted: str
) -> None:
    """A new key is pasted into Replace token, which shows nothing of it, and
    the attention sends whoever pastes it to the bot's zuliprc."""
    config = {**CONFIG, "api_key": pasted}
    assert ZulipConnectionConfig.model_validate(config).api_key == API_KEY
    await ZulipAdapter.verify_credentials(
        config, outbound_policy=OutboundPolicy.parse("")
    )
    [asked] = zulip.sent("GET", "/api/v1/users/me")
    sent = base64.b64encode(f"{BOT_EMAIL}:{API_KEY}".encode()).decode()
    assert asked.headers["authorization"] == f"Basic {sent}"


async def test_a_zuliprc_key_line_with_no_key_is_refused_as_missing(
    zulip: FakeZulip,
) -> None:
    with pytest.raises(BridgeCredentialError, match="API key is missing"):
        await ZulipAdapter.check_setup(
            {**CONFIG, "api_key": "key="}, outbound_policy=OutboundPolicy.parse("")
        )
    assert zulip.requests == []


async def test_an_address_that_does_not_resolve_is_named_as_out_of_reach() -> None:
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.server_info(
            "https://zulip.invalid", outbound_policy=OutboundPolicy.parse("")
        )
    assert str(refused.value).startswith(
        "Could not reach Zulip at https://zulip.invalid"
    )
    assert "may not connect" not in str(refused.value)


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


@pytest.mark.parametrize(
    ("status", "passing", "dead"),
    [
        (302, False, True),
        (400, False, True),
        (401, False, True),
        (403, False, True),
        (404, False, True),
        (405, False, True),
        (407, False, True),
        (408, True, False),
        (413, False, False),
        (414, False, False),
        (421, False, True),
        (451, False, True),
        (502, True, False),
    ],
)
def test_a_page_in_front_of_zulip_is_sorted_by_its_status(
    status: int, passing: bool, dead: bool
) -> None:
    """Only what such a page answers every request with (a sign-in, a client
    certificate asked for, an address that is not Zulip's) leaves the bot
    unable to act; a timeout or an outage is tried again, and a refusal of
    one request (a proxy's 413 for a large upload, 414 for a long address)
    is that request's."""
    page = _zulip("NOT_JSON", f"Zulip answered {status} without JSON", status=status)
    assert client.transient(page) is passing
    assert client.dead_bot(page) is dead
    assert (client.dead_bot_attention(page, SERVER) is not None) is dead


def test_a_name_that_does_not_resolve_is_tried_again() -> None:
    unresolved = OutboundHostUnresolved("zulip.example.com does not resolve")
    assert client.transient(unresolved)
    assert _passing(unresolved)


@pytest.mark.parametrize(
    ("msg", "said"),
    [
        ("Invalid API key", "Zulip no longer accepts the bot's API key"),
        ("Malformed API key", "Zulip no longer accepts the bot's API key"),
        ("Account is deactivated", "The Zulip bot is deactivated"),
        (
            "This organization has been deactivated",
            f"The Zulip organization at {SERVER} is deactivated",
        ),
        (
            "Account is not associated with this subdomain",
            "another Zulip organization",
        ),
        (
            "Missing authorization header for basic auth",
            "refused the bot's credentials: Missing authorization header",
        ),
    ],
)
def test_what_zulip_says_of_the_bots_credentials_is_what_the_admin_is_told(
    msg: str, said: str
) -> None:
    """Zulip answers every refusal of a bot's credentials with UNAUTHORIZED,
    the reason in its words. A new key goes in where Switch Console takes
    one: Replace token, which asks for the key alone."""
    attention = client.dead_bot_attention(
        _zulip("UNAUTHORIZED", msg, status=401), SERVER
    )
    assert attention is not None and said in attention
    if "key" in said or "bot is deactivated" in said or "credentials" in said:
        assert "Replace token" in attention
        assert "what follows key= in the bot's zuliprc" in attention
    assert "settings." not in attention


@pytest.mark.timeout(5)
def test_an_error_raised_from_itself_ends_every_walk_of_its_causes() -> None:
    """`raise exc from exc` makes `exc` its own cause."""
    dead = _zulip("USER_DEACTIVATED", "Account is deactivated", status=401)
    dead.__cause__ = dead
    assert list(islice(_causes(dead), 3)) == [dead]
    assert not _passing(dead)
    assert zulip_error_in(dead) is dead
    looped = RuntimeError("wrapped")
    inner = RuntimeError("inner")
    looped.__cause__, inner.__cause__ = inner, looped
    assert list(islice(_causes(looped), 5)) == [looped, inner]
    assert zulip_error_in(looped) is None
    assert not _passing(looped)


def test_a_rate_limit_handed_back_on_a_reply_is_waited_out() -> None:
    """A reply posted while a message is handled (a lobby notice, a
    command's answer) can be rate-limited too, and comes back in Switch's
    own terms with Zulip's answer as its cause."""
    limit = _zulip("RATE_LIMIT_HIT", status=429, retry_after=30.0)
    handed_back = PlatformThrottled("rate-limited", retry_after=30.0)
    handed_back.__cause__ = limit
    redraw = RichContentThrottled(retry_after=30.0, text="x")
    redraw.__cause__ = limit
    refused = PlatformRefused("refused", reason="no", channel_reachable=True)
    refused.__cause__ = _zulip("BAD_REQUEST", "Message too long")
    assert _passing(handed_back) and _passing(redraw)
    assert not _passing(refused)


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


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (_zulip("RATE_LIMIT_HIT", status=429, retry_after=1.0), "rate_limited"),
        (_zulip("UNAUTHORIZED", "Invalid API key", status=401), "auth"),
        (_zulip("NOT_JSON", status=302), "auth"),
        (_zulip("BAD_REQUEST", "Not authorized to send to channel 'ops'"), "forbidden"),
        (_zulip("STREAM_DOES_NOT_EXIST"), "forbidden"),
        (_zulip("NOT_JSON", status=502), "platform_error"),
        (_zulip("BAD_REQUEST", "Message too long"), "other"),
    ],
)
def test_zulips_refusals_are_counted_by_what_they_ask_for(
    exc: ZulipError, kind: str
) -> None:
    assert classify_bridge_error(exc, ZulipAdapter) == kind


def test_a_refusal_in_switchs_terms_is_counted_by_zulips_answer() -> None:
    limited = PlatformThrottled("rate-limited", retry_after=30.0)
    limited.__cause__ = _zulip("RATE_LIMIT_HIT", status=429, retry_after=30.0)
    gone = PlatformRefused("refused", reason="gone", channel_reachable=False)
    gone.__cause__ = _zulip("BAD_REQUEST", "Not authorized to send to channel 'ops'")
    assert classify_bridge_error(limited, ZulipAdapter) == "rate_limited"
    assert classify_bridge_error(gone, ZulipAdapter) == "forbidden"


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


def _user_named(user_id: int) -> str:
    return f"user{user_id}"


@pytest.mark.parametrize(
    ("content", "topic"),
    [
        (
            "Fixed `parse_config` crash in test_zulip.py",
            "Fixed parse_config crash in test_zulip.py",
        ),
        ("Edit `__init__.py` and __main__.py", "Edit __init__.py and __main__.py"),
        ("PR #2764 is ready", "PR #2764 is ready"),
        ("C# build fails", "C# build fails"),
        ("Use ~/bin and a > b", "Use ~/bin and a > b"),
        ("**Bold**, *it*, ~~gone~~ and ***both***", "Bold, it, gone and both"),
        ("ask @_**Alice|5** and @**Bob**", "ask @Alice and @Bob"),
        (
            "Hi! Mention @**|5** to get my attention.",
            "Hi! Mention @user5 to get my attention.",
        ),
        ("ask @_**|7** and @**A|B** now", "ask @user7 and @A|B now"),
        (
            "ask @\u200b**|99** and @\u200b**Ann Lee|12** now",
            "ask @user99 and @Ann Lee now",
        ),
        ("ask @_*devs* and @*ops* now", "ask @devs and @ops now"),
        ("\u2714 Deployed to prod", "Deployed to prod"),
        ("\u2714 \u2714 twice", "twice"),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "a | b"),
        ("|  just one cell  |  \t", "just one cell"),
        ("---\nafter the rule", "after the rule"),
        ("```python\nprint(1)\n```\nHere is the fix", "Here is the fix"),
        ("```quote\nsomeone said\n```\nmy reply", "my reply"),
        ("```spoiler Secret plan\nhidden\n```", "hidden"),
        ("> - only a quote", "only a quote"),
        ("@Alice, the build is done.", "the build is done."),
        ("@**Alice Smith**: hello", "hello"),
        ("@**Alice**, @Bob: hi", "hi"),
        (
            "Wikipedia: [Python](https://en.wikipedia.org/wiki/Python_(language)) is fun",
            "Wikipedia: Python is fun",
        ),
        ("See [`config.py`](https://example.com/c) now", "See config.py now"),
        ("[draft [notes](https://example.com/n)", "[draft notes"),
        ("\x1b[32m✓ 42 tests passed\x1b[0m", "✓ 42 tests passed"),
        ("\x07FAILED\x00 3 tests", "FAILED 3 tests"),
        ("\u200b\ufeff\u2060\nreal start", "real start"),
        ("general chat", NEW_CONVERSATION_TOPIC),
        ("(no topic)", NEW_CONVERSATION_TOPIC),
    ],
)
def test_a_new_topic_reads_as_the_post_does_where_zulip_shows_it(
    content: str, topic: str
) -> None:
    assert ztext.new_topic(content, 60, _user_named) == topic


def test_a_mention_in_a_quote_is_silent_and_one_in_code_is_none() -> None:
    """Zulip silences every mention in a quote, `>` lines and `quote` fences
    alike, and reads none in code; a spoiler's stand."""
    seen: list[tuple[str, int | None, bool]] = []

    def target(name: str, user_id: int | None, silent: bool) -> str:
        seen.append((name, user_id, silent))
        return f"<{user_id}{'s' if silent else ''}>"

    raw = (
        "@**|1** said:\n"
        "```quote\n@**|2** please\n```\n"
        "> @**|3** too\n"
        "```python\n@**|4**\n```\n"
        "```spoiler Ask\n@**|5**\n```\n"
        "and `@**|6**` @**|7**"
    )
    assert ztext.translate_inbound(raw, target) == (
        "<1> said:\n"
        "```quote\n<2s> please\n```\n"
        "> <3s> too\n"
        "```python\n@**|4**\n```\n"
        "```spoiler Ask\n<5>\n```\n"
        "and `@**|6**` <7>"
    )
    assert [user_id for _, user_id, _ in seen] == [1, 2, 3, 5, 7]


def test_an_edit_cut_to_fit_cuts_between_words() -> None:
    room = 200 - len(ztext.EDIT_CUT_MARKER)
    content = "w" * (room - 4) + " " + "@**|12345** and more after it " * 10
    cut = ztext.fit_edit(content, 200)
    assert len(cut) <= 200 and cut.endswith(ztext.EDIT_CUT_MARKER)
    kept = cut.removesuffix(ztext.EDIT_CUT_MARKER)
    assert kept == content[: len(kept)]
    assert kept.count("@**") == kept.count("@**|12345**")


def test_a_channel_named_with_markup_is_linked_by_its_id() -> None:
    assert ztext.channel_link("ops", "https://z.example.com", 3) == "#**ops**"
    assert ztext.channel_link("a*b > c", "https://z.example.com/", 3) == (
        "[#a&#42;b &gt; c](https://z.example.com/#narrow/channel/3)"
    )
    assert ztext.channel_link("[x] & $$y", "https://z.example.com", 4) == (
        "[#&#91;x&#93; &amp; &#36;&#36;y](https://z.example.com/#narrow/channel/4)"
    )


def test_a_polls_question_reads_without_markup() -> None:
    assert ztext.unmarked(
        "Deploy **prod** per [PR 7](https://x.example/7), `now`, @**|5**?",
        _user_named,
    ) == ("Deploy prod per PR 7, now, @user5?")


def test_a_mention_by_id_alone_is_read_as_one_by_its_id() -> None:
    """Switch writes `@**|id**`: it names nobody by name, and its id is the
    person's, not part of a name."""
    seen: list[tuple[str, int | None, bool]] = []

    def target(name: str, user_id: int | None, silent: bool) -> str:
        seen.append((name, user_id, silent))
        return f"<{user_id}>"

    raw = "hi @**|5**, @_**|6** and @**Bob|7**"
    assert ztext.translate_inbound(raw, target) == "hi <5>, <6> and <7>"
    assert seen == [("", 5, False), ("", 6, True), ("Bob", 7, False)]
    assert ztext.mentioned_names(raw) == ["Bob"]


@pytest.mark.parametrize(
    "line",
    ["|" + " " * 100_000 + "x", "|" + "\t" * 100_000 + "|x", "[" * 100_000],
    ids=["a table row's spaces", "a table row's tabs", "brackets"],
)
def test_naming_a_topic_takes_no_longer_than_reading_its_line(line: str) -> None:
    """A topic is named on the event loop, and core lets a line this long
    through: naming it costs time in step with the line, not its square."""
    started = time.perf_counter()
    ztext.new_topic(line, 60, _user_named)
    assert time.perf_counter() - started < 0.5


@settings(deadline=None)
@given(content=st.text(), limit=st.integers(min_value=10, max_value=60))
def test_whatever_an_agent_writes_names_a_topic_zulip_takes_as_written(
    content: str, limit: int
) -> None:
    topic = ztext.new_topic(content, limit, _user_named)
    assert topic and topic == topic.strip() and len(topic) <= limit
    assert topic not in ("general chat", "(no topic)")
    for char in topic:
        assert unicodedata.category(char) not in ("Cc", "Cs"), repr(topic)
        assert not 0xFDD0 <= ord(char) <= 0xFDEF, repr(topic)
        assert ord(char) & 0xFFFE != 0xFFFE, repr(topic)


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


def _only_existing_topics(zulip: FakeZulip, stream_id: int) -> None:
    """Refuse the bot a topic with no messages yet in `stream_id`, as Zulip
    does where neither it nor its owner may start topics there."""

    async def refuse_new(request: httpx.Request) -> httpx.Response:
        sent = form(request)
        if sent.get("to") == str(stream_id) and not any(
            m.get("stream_id") == stream_id and m["subject"] == sent.get("topic")
            for m in zulip.messages.values()
        ):
            return error(
                "BAD_REQUEST",
                "You do not have permission to create new topics in this channel.",
            )
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", refuse_new)


async def test_where_the_bot_may_start_no_topic_a_new_post_goes_to_general_chat(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "", "morning")
    _only_existing_topics(zulip, ops)
    adapter, _ = await _quiet(zulip)
    try:
        ref = await adapter.send_message(str(ops), "deployer", "Deploy done")
        await adapter.send_message(str(ops), "deployer", "and verified", ref)
    finally:
        await adapter.stop()
    assert ref is not None and zulip.messages[int(ref)]["subject"] == ""
    assert zulip.posted()[-1]["topic"] == ""
    assert "lets the bot start no topics" in caplog.text


async def test_where_no_place_takes_a_new_post_the_refusal_names_the_setting(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    _only_existing_topics(zulip, ops)
    adapter, _ = await _quiet(zulip)
    try:
        with pytest.raises(PlatformRefused) as raised:
            await adapter.send_message(str(ops), "deployer", "Deploy done")
    finally:
        await adapter.stop()
    assert raised.value.channel_reachable
    assert "Who can start new topics" in raised.value.reason
    assert ZulipAdapter.classify_refusal(raised.value) == "permanent"
    assert not ZulipAdapter.refused_as_gone(raised.value)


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


async def test_a_split_that_leaves_only_blank_lines_between_parts_skips_them(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    adapter._message_limit = 100
    first = "a" * (100 - len("**deployer:** "))
    try:
        await adapter.send_message(str(ops), "deployer", f"{first}\n\n\n\n{'b' * 100}")
    finally:
        await adapter.stop()
    assert [p["content"] for p in zulip.posted()] == [
        f"**deployer:** {first}",
        "b" * 100,
    ]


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
    assert zulip.posted()[-1]["content"] == (
        "*Only 1 of 2 parts of this message could be delivered; Zulip refused "
        "the rest.*"
    )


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


async def test_a_rate_limit_page_in_front_of_zulip_is_a_rate_limit(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: httpx.Response(
            429, headers={"Retry-After": "30"}, text="<html>Slow down</html>"
        ),
    )
    try:
        with pytest.raises(PlatformThrottled) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
    finally:
        await adapter.stop()
    assert raised.value.retry_after == 30.0
    assert adapter._dead is None


async def test_a_rate_limit_on_the_look_ups_that_place_a_post_is_handed_back(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail("GET", "/api/v1/messages", lambda: rate_limited(30.0))
    try:
        with pytest.raises(PlatformThrottled) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
    finally:
        await adapter.stop()
    assert raised.value.retry_after == 30.0
    assert not zulip.posted()


@pytest.mark.parametrize(
    "answer",
    [
        lambda: html(502),
        lambda: error("UNAUTHORIZED", "Account is deactivated", status=401),
    ],
)
async def test_an_outage_or_a_dead_bot_on_a_send_is_raised_as_itself(
    zulip: FakeZulip, answer: Callable[[], httpx.Response]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    try:
        zulip.fail("POST", "/api/v1/messages", answer)
        with pytest.raises(ZulipError) as posted:
            await adapter.send_message(str(ops), "deployer", "hi", None)
        zulip.fail("POST", "/api/v1/user_uploads", answer)
        with pytest.raises(ZulipError) as uploaded:
            await adapter.send_attachment(
                str(ops), "deployer", "log.txt", "text/plain", b"x"
            )
    finally:
        await adapter.stop()
    assert posted.value.__cause__ is not posted.value
    assert uploaded.value.__cause__ is not uploaded.value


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
    """Zulip answers a bot asking after a private channel it is not in as it
    answers one that isn't there: "Invalid channel ID"."""
    ops = zulip.add_stream("ops", private=True, bot_in=False)
    adapter, _ = await _quiet(zulip)
    try:
        assert await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
        assert await adapter.confirm_gone("404", _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()


async def test_a_private_channel_an_admin_bot_left_is_confirmed_gone(
    zulip: FakeZulip,
) -> None:
    """An admin bot still sees the channel, so whether it is in it is asked."""
    zulip.bot_is_admin = True
    ops = zulip.add_stream("ops", private=True, bot_in=False)
    adapter, _ = await _quiet(zulip)
    try:
        assert await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()
    assert zulip.sent("GET", f"/api/v1/users/{BOT_ID}/subscriptions/{ops}")


async def test_a_private_channel_left_since_it_was_last_read_is_confirmed_gone(
    zulip: FakeZulip,
) -> None:
    """The channel's settings, read before the bot left, still say private;
    Zulip then answers whether the bot is in it with "Invalid channel ID"."""
    ops = zulip.add_stream("ops", private=True)
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "GET",
        f"/api/v1/users/{BOT_ID}/subscriptions/{ops}",
        lambda: error("BAD_REQUEST", "Invalid channel ID"),
    )
    try:
        assert await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()


def _dropped() -> httpx.Response:
    raise httpx.ConnectError("the connection to Zulip dropped")


@pytest.mark.parametrize(
    ("asked", "answer"),
    [
        ("/api/v1/streams/", lambda: html(502)),
        (
            "/api/v1/streams/",
            lambda: error("UNAUTHORIZED", "Invalid API key", status=401),
        ),
        ("/api/v1/streams/", _dropped),
        ("/api/v1/streams/", lambda: html(400)),
        (f"/api/v1/users/{BOT_ID}/subscriptions/", lambda: html(502)),
        (f"/api/v1/users/{BOT_ID}/subscriptions/", _dropped),
        (f"/api/v1/users/{BOT_ID}/subscriptions/", lambda: html(400)),
        (
            f"/api/v1/users/{BOT_ID}/subscriptions/",
            lambda: error("BAD_REQUEST", "Invalid user ID"),
        ),
    ],
)
async def test_a_channel_zulip_could_not_answer_for_is_not_confirmed_gone(
    zulip: FakeZulip, asked: str, answer: Callable[[], httpx.Response]
) -> None:
    """Only Zulip's own answer that the channel is out of reach confirms
    it: a page in front of Zulip, of whatever status, is no answer."""
    zulip.bot_is_admin = True
    ops = zulip.add_stream("ops", private=True, bot_in=False)
    adapter, _ = await _quiet(zulip)
    zulip.fail("GET", asked, answer)
    try:
        assert not await adapter.confirm_gone(str(ops), _zulip("STREAM_DOES_NOT_EXIST"))
    finally:
        await adapter.stop()


async def test_a_private_channel_the_bot_lost_unnoticed_refuses_a_post_as_gone(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", private=True, members=(PERSON,))
    adapter, _ = await _quiet(zulip)
    zulip.streams[ops]["subscribers"].discard(BOT_ID)
    zulip.fail(
        "GET",
        f"/api/v1/streams/{ops}",
        lambda: error("BAD_REQUEST", "Invalid channel ID"),
        times=2,
    )
    try:
        with pytest.raises(PlatformRefused) as raised:
            await adapter.send_message(str(ops), "deployer", "hi", None)
        assert not raised.value.channel_reachable
        assert ZulipAdapter.refused_as_gone(raised.value)
        assert ZulipAdapter.classify_refusal(raised.value) == "bounded"
        assert await adapter.confirm_gone(str(ops), raised.value)
    finally:
        await adapter.stop()
    assert not zulip.posted()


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
        {"Ann Lee": "5", "Alex Kim": "6", "alex kim": "7", "Bot": "bot-id", "Ann": "8"}
    )
    assert adapter._render_outbound("@Ann Lee and @Ann Leeds") == (
        "@**|5** and @Ann Leeds"
    )
    assert adapter._render_outbound("(@ann), @Ann's and @Ann.") == (
        "(@**|8**), @**|8**'s and @**|8**."
    )
    assert adapter._render_outbound(
        "@Ann-Marie, @Ann.x, @Ann_2 and @Ann Lee-Smithers"
    ) == ("@Ann-Marie, @Ann.x, @Ann_2 and @Ann Lee-Smithers")
    assert adapter._render_outbound(
        "see https://medium.com/@ann, [docs](https://x.example/@ann/page), "
        "[docs](@Ann) and /@Ann"
    ) == (
        "see https://medium.com/@ann, [docs](https://x.example/@ann/page), "
        "[docs](@Ann) and /@Ann"
    )
    assert adapter._render_outbound("`x`@Ann and [a](b)@Ann") == (
        "`x`@Ann and [a](b)@Ann"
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
    escaped = "@\u200b**|5** stays as escaped"
    assert adapter._render_outbound(escaped) == escaped
    assert adapter._render_outbound(adapter._render_outbound(escaped)) == escaped


def test_code_keeps_its_mentions_as_written() -> None:
    """Zulip notifies and pages nobody from code, so it is left as written,
    where a hidden character would break copying it."""
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    code = "`@**all**` and `@**Ann Lee**`\n```\n@**all** @**Bob**\n```"
    assert adapter.translate_outbound(code) == code
    assert adapter.translate_outbound("@**all** and @**Bob**") == (
        "@\u200ball and @\u200b**Bob**"
    )
    spoiler = "```spoiler Hidden\n@**Bob** and @**all**\n```"
    assert adapter.translate_outbound(spoiler) == (
        "```spoiler Hidden\n@\u200b**Bob** and @\u200ball\n```"
    )


def test_the_bot_hears_its_name_in_any_case() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    adapter._bot_name = "Switch Bot"
    assert adapter._mentions_bot("hey @**switch bot**, look")
    assert not adapter._mentions_bot("hey @**switch**, look")


def test_a_name_whose_lowercase_is_longer_is_still_a_mention() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    adapter.prime_mention_targets({"\u0130pek Y\u0131lmaz": "5"})
    assert adapter._render_outbound(
        "@\u0130pek Y\u0131lmaz, @ipek y\u0131lmaz and @IPEK YILMAZ"
    ) == ("@**|5**, @**|5** and @**|5**")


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


@pytest.mark.parametrize(
    "notice", [WILDCARD_MENTION_NOTE, EDIT_CUT_MARKER.strip()], ids=["wildcard", "cut"]
)
def test_a_notice_is_in_the_italics_zulip_draws(notice: str) -> None:
    """Zulip draws `*text*` in italics and shows `_text_` as written."""
    assert ztext._EMPHASIS.fullmatch(notice)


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


async def test_a_mark_rate_limited_holds_marks_back_and_a_refusal_is_for_good(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "deploys", "go")
    other = zulip.post(PERSON, ops, "deploys", "and this")
    adapter, _ = await _quiet(zulip)
    try:
        zulip.fail(
            "POST", f"/api/v1/messages/{asked}/reactions", lambda: rate_limited(0.5)
        )
        with pytest.raises(ZulipReactionsRateLimited) as limited:
            await adapter.mark_activity(
                str(ops), str(asked), agent_name="a", mark="working", on=True
            )
        assert ZulipAdapter.classify_refusal(limited.value) == "transient"
        with pytest.raises(ZulipReactionsRateLimited):
            await adapter.mark_activity(
                str(ops), str(other), agent_name="b", mark="working", on=True
            )
        assert not zulip.sent("POST", f"/api/v1/messages/{other}/reactions")
        await asyncio.sleep(0.55)
        await adapter.mark_activity(
            str(ops), str(other), agent_name="b", mark="working", on=True
        )
        assert len(zulip.sent("POST", f"/api/v1/messages/{other}/reactions")) == 1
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


async def test_a_file_too_large_for_a_proxy_in_front_of_zulip_is_named(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail("POST", "/api/v1/user_uploads", lambda: html(413))
    try:
        await adapter.send_attachment(
            str(ops), "deployer", "big.bin", "application/octet-stream", b"x", "logs"
        )
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["content"] == (
        "**deployer:** logs\n"
        "*sent big.bin, which Zulip would not take: too large for the server "
        "(HTTP 413)*"
    )
    assert adapter._dead is None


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
        "*sent big.bin, which Zulip would not take: File too large*\n"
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


async def test_a_file_zulip_will_not_take_names_its_topic_in_plain_words(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _quiet(zulip)
    zulip.fail(
        "POST", "/api/v1/user_uploads", lambda: error("BAD_REQUEST", "File too large")
    )
    try:
        await adapter.send_attachment(
            str(ops), "deployer", "my_report.pdf", "application/pdf", b"x"
        )
    finally:
        await adapter.stop()
    assert zulip.posted()[-1]["topic"] == (
        "sent my_report.pdf, which Zulip would not take: File too…"
    )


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
