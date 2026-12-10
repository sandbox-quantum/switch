"""The Zulip adapter against Zulip's HTTP API, mocked at the transport.

Payloads are the shapes a Zulip 12 server answered with when the adapter was
built against one; ids, names and keys are made up.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    MessagePartlySent,
    PlatformAdapter,
    RequestCard,
    RichContentFailed,
)
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    InboundCommand,
    InboundMessage,
)
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.bridges.collaboration.session.renderers.neutral import request_summary
from switch_core.bridges.collaboration.zulip import adapter as zulip
from switch_core.bridges.collaboration.zulip.adapter import (
    DIRECT_MESSAGE_ANSWER,
    EDIT_CUT_MARKER,
    NEW_CONVERSATION_TOPIC,
    ZulipAdapter,
    ZulipConnectionConfig,
    ZulipError,
)
from switch_core.outbound import GuardedAsyncClient, OutboundPolicy, OutboundURLRefused

from .agent_senders import every_sender_an_agent
from .session_fixtures import open_request

SERVER = "https://chat.example.com"
BOT_ID = 10
PERSON_ID = 9
STREAM_ID = 6
CONFIG = {
    "server_url": SERVER,
    "bot_email": "switch-bot@chat.example.com",
    "api_key": "made-up-key",
}

Handler = Callable[[httpx.Request], httpx.Response]


def _ok(**fields: Any) -> httpx.Response:
    return httpx.Response(200, json={"result": "success", "msg": "", **fields})


def _form(request: httpx.Request) -> dict[str, str]:
    return {
        key: values[0] for key, values in parse_qs(request.content.decode()).items()
    }


class Zulip:
    """A Zulip server that answers what a test sets and records what it was asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Handler] = {}
        self.next_id = 100

    def on(self, method: str, path: str, handler: Handler) -> None:
        self.routes[(method, path)] = handler

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        return handler(request)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Zulip:
    fake = Zulip()

    def client(
        config: ZulipConnectionConfig, policy: OutboundPolicy
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=config.server_url,
            auth=(config.bot_email, config.api_key),
            transport=httpx.MockTransport(fake),
        )

    def download_client(policy: OutboundPolicy) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(fake), follow_redirects=True
        )

    monkeypatch.setattr(zulip, "_client", client)
    monkeypatch.setattr(zulip, "_download_client", download_client)
    fake.on(
        "GET",
        "/api/v1/users/me",
        lambda r: _ok(user_id=BOT_ID, full_name="Switch", is_bot=True),
    )
    fake.on(
        "GET",
        f"/api/v1/streams/{STREAM_ID}",
        lambda r: _ok(
            stream={"stream_id": STREAM_ID, "name": "ops", "invite_only": False}
        ),
    )
    fake.on(
        "GET",
        f"/api/v1/users/{PERSON_ID}",
        lambda r: _ok(user={"user_id": PERSON_ID, "is_bot": False}),
    )
    return fake


def _topic_rooted_at(root_id: int) -> Handler:
    return lambda r: _ok(messages=[{"id": root_id, "subject": "deploys"}])


async def _started(server: Zulip) -> tuple[ZulipAdapter, list[Any]]:
    heard: list[Any] = []

    async def hear(item: Any) -> None:
        heard.append(item)

    async def ignore(item: Any) -> None:
        return None

    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    every_sender_an_agent(adapter)
    adapter.set_listening(False)
    adapter.set_outbound_policy(OutboundPolicy.parse(""))
    await adapter.start(hear, hear, ignore, ignore, ignore)
    return adapter, heard


def _message(**fields: Any) -> dict[str, Any]:
    return {
        "id": 15,
        "type": "stream",
        "stream_id": STREAM_ID,
        "display_recipient": "ops",
        "subject": "deploys",
        "sender_id": PERSON_ID,
        "sender_full_name": "Test Person",
        "sender_email": "user9@chat.example.com",
        "content": "hello",
        **fields,
    }


# ── Config ───────────────────────────────────────────────────────────────────


def test_a_server_url_is_kept_as_its_origin() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": f"{SERVER}/"}
    )
    assert config.server_url == SERVER


def test_plain_http_is_accepted_only_for_this_machine() -> None:
    local = {**CONFIG, "server_url": "http://zulip.localhost:9991"}
    assert (
        ZulipConnectionConfig.model_validate(local).server_url
        == "http://zulip.localhost:9991"
    )
    with pytest.raises(ValidationError, match="https"):
        ZulipConnectionConfig.model_validate(
            {**CONFIG, "server_url": "http://chat.example.com"}
        )


def test_a_server_url_with_a_path_is_refused() -> None:
    with pytest.raises(ValidationError, match="no path"):
        ZulipConnectionConfig.model_validate(
            {**CONFIG, "server_url": f"{SERVER}/api/v1"}
        )


def test_a_server_url_carrying_a_password_is_refused() -> None:
    with pytest.raises(ValidationError, match="user name or password"):
        ZulipConnectionConfig.model_validate(
            {**CONFIG, "server_url": "https://user:secret@chat.example.com"}
        )


def test_a_server_urls_port_is_kept() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": "https://chat.example.com:8443"}
    )
    assert config.server_url == "https://chat.example.com:8443"


def test_the_server_url_is_what_the_outbound_policy_checks() -> None:
    assert ZulipAdapter.outbound_urls(CONFIG) == [SERVER]


# ── Credentials and failures ─────────────────────────────────────────────────


async def test_a_bots_credentials_are_accepted(server: Zulip) -> None:
    await ZulipAdapter.verify_credentials(
        CONFIG, outbound_policy=OutboundPolicy.parse("")
    )
    assert len(server.sent("GET", "/api/v1/users/me")) == 1


async def test_a_wrong_key_is_refused_in_zulips_own_words(server: Zulip) -> None:
    server.on(
        "GET",
        "/api/v1/users/me",
        lambda r: httpx.Response(
            401,
            json={
                "result": "error",
                "code": "UNAUTHORIZED",
                "msg": "Malformed API key",
            },
        ),
    )
    with pytest.raises(BridgeCredentialError, match="Malformed API key"):
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )


async def test_a_persons_credentials_are_refused_with_how_to_make_a_bot(
    server: Zulip,
) -> None:
    server.on(
        "GET",
        "/api/v1/users/me",
        lambda r: _ok(user_id=PERSON_ID, full_name="Test Person", is_bot=False),
    )
    with pytest.raises(BridgeCredentialError, match="generic bot"):
        await ZulipAdapter.verify_credentials(
            CONFIG, outbound_policy=OutboundPolicy.parse("")
        )


def test_failures_are_classified_from_their_types() -> None:
    assert (
        ZulipAdapter.classify_failure(ZulipError("UNAUTHORIZED", "no")) == "auth_failed"
    )
    assert (
        ZulipAdapter.classify_failure(ZulipError("BAD_REQUEST", "no"))
        == "platform_error"
    )
    assert ZulipAdapter.classify_failure(httpx.ConnectError("down")) == "network"
    assert ZulipAdapter.classify_failure(ValueError("not ours")) is None


# ── Inbound ──────────────────────────────────────────────────────────────────


async def test_a_reply_in_a_topic_is_relayed_under_the_topics_first_message(
    server: Zulip,
) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(12))
    adapter, heard = await _started(server)

    await adapter._relay(_message(content="@**helper** check the logs"), [])

    [inbound] = heard
    assert isinstance(inbound, InboundMessage)
    assert inbound.channel_id == str(STREAM_ID)
    assert inbound.channel_type == "channel_public"
    assert inbound.sender_id == str(PERSON_ID)
    assert inbound.sender_name == "Test Person"
    assert inbound.content == "@helper check the logs"
    assert inbound.message_ref == "15"
    assert inbound.root_id == "12"
    assert inbound.channel_name == "ops"
    assert inbound.self_mention_token is None


async def test_the_first_message_of_a_topic_is_a_threads_root(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    adapter, heard = await _started(server)

    await adapter._relay(_message(), [])

    assert heard[0].root_id is None


async def test_tagging_the_bot_itself_is_reported_by_its_name(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    adapter, heard = await _started(server)

    await adapter._relay(_message(content="@**Switch** who is here?"), ["mentioned"])

    assert heard[0].self_mention_token == "Switch"
    assert adapter.render_app_mention("Switch") == "@**Switch**"


async def test_a_bang_command_is_relayed_as_a_command(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(12))
    adapter, heard = await _started(server)

    await adapter._relay(_message(content="!invite-agent @helper"), [])

    [command] = heard
    assert isinstance(command, InboundCommand)
    assert (command.command, command.args) == ("invite-agent", "@helper")
    assert command.root_id == "12"


async def test_the_bots_own_messages_are_neither_relayed_nor_answered(
    server: Zulip,
) -> None:
    adapter, heard = await _started(server)

    await adapter._relay(_message(sender_id=BOT_ID), [])
    await adapter._relay(_message(type="private", sender_id=BOT_ID), [])

    assert heard == []
    assert server.sent("POST", "/api/v1/messages") == []


async def test_a_direct_message_is_answered_with_where_to_write(
    server: Zulip,
) -> None:
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=31))
    adapter, heard = await _started(server)

    await adapter._relay(_message(type="private"), [])

    assert heard == []
    [answer] = server.sent("POST", "/api/v1/messages")
    assert _form(answer) == {
        "type": "direct",
        "to": f"[{PERSON_ID}]",
        "content": DIRECT_MESSAGE_ANSWER,
    }


async def test_a_direct_message_from_another_bot_is_not_answered(
    server: Zulip,
) -> None:
    server.on(
        "GET",
        "/api/v1/users/44",
        lambda r: _ok(user={"user_id": 44, "is_bot": True}),
    )
    adapter, heard = await _started(server)

    await adapter._relay(_message(type="private", sender_id=44), [])

    assert heard == []
    assert server.sent("POST", "/api/v1/messages") == []


async def test_a_streams_privacy_is_asked_once_for_many_messages(
    server: Zulip,
) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(12))
    adapter, heard = await _started(server)

    await adapter._relay(_message(id=15), [])
    await adapter._relay(_message(id=16), [])

    assert len(heard) == 2
    assert len(server.sent("GET", f"/api/v1/streams/{STREAM_ID}")) == 1


async def test_what_arrived_while_not_listening_is_relayed_and_marked_read(
    server: Zulip,
) -> None:
    def history(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("anchor") == "first_unread":
            return _ok(messages=[_message(id=21), _message(id=22)])
        return _ok(messages=[{"id": 21, "subject": "deploys"}])

    server.on("GET", "/api/v1/messages", history)
    server.on("POST", "/api/v1/messages/flags", lambda r: _ok())
    adapter, heard = await _started(server)

    await adapter._relay_unread()

    assert [m.message_ref for m in heard] == ["21", "22"]
    [marked] = server.sent("POST", "/api/v1/messages/flags")
    assert _form(marked) == {"messages": "[21, 22]", "op": "add", "flag": "read"}


def _topics(broken: str) -> Handler:
    """Topic roots for every topic but `broken`, which has lost its messages."""

    def answer(request: httpx.Request) -> httpx.Response:
        narrow = json.loads(request.url.params["narrow"])
        if {"operator": "topic", "operand": broken} in narrow:
            return _ok(messages=[])
        return _ok(messages=[{"id": 1, "subject": "deploys"}])

    return answer


def _event(event_id: int, **fields: Any) -> dict[str, Any]:
    return {"id": event_id, "type": "message", "message": _message(**fields)}


async def test_a_message_that_fails_is_left_unread_and_the_rest_are_marked_read(
    server: Zulip,
) -> None:
    server.on("GET", "/api/v1/messages", _topics(broken="gone"))
    server.on("POST", "/api/v1/messages/flags", lambda r: _ok())
    adapter, heard = await _started(server)

    last = await adapter._relay_events(
        [_event(5, id=50), _event(6, id=60, subject="gone"), _event(7, id=70)], 4
    )

    assert last == 7
    assert [m.message_ref for m in heard] == ["50", "70"]
    [marked] = server.sent("POST", "/api/v1/messages/flags")
    assert _form(marked)["messages"] == "[50, 70]"


async def test_a_message_zulip_could_not_answer_for_is_asked_for_again(
    server: Zulip,
) -> None:
    def topics(request: httpx.Request) -> httpx.Response:
        if {"operator": "topic", "operand": "flaky"} in json.loads(
            request.url.params["narrow"]
        ):
            raise httpx.ConnectError("down")
        return _ok(messages=[{"id": 1, "subject": "deploys"}])

    server.on("GET", "/api/v1/messages", topics)
    server.on("POST", "/api/v1/messages/flags", lambda r: _ok())
    adapter, heard = await _started(server)

    with pytest.raises(httpx.ConnectError):
        await adapter._relay_events(
            [_event(5, id=50), _event(6, id=60, subject="flaky"), _event(7, id=70)], 4
        )

    assert [m.message_ref for m in heard] == ["50"]
    [marked] = server.sent("POST", "/api/v1/messages/flags")
    assert _form(marked)["messages"] == "[50]"


async def test_a_backlog_cut_short_is_relayed_again_from_a_new_queue(
    server: Zulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(zulip, "_RETRY_SECONDS", 0)
    queues = iter(["q1", "q2"])
    server.on(
        "POST",
        "/api/v1/register",
        lambda r: _ok(queue_id=next(queues), last_event_id=-1),
    )
    backlog_asked = 0

    def history(request: httpx.Request) -> httpx.Response:
        nonlocal backlog_asked
        if request.url.params.get("anchor") != "first_unread":
            return _ok(messages=[{"id": 21, "subject": "deploys"}])
        backlog_asked += 1
        if backlog_asked == 1:
            raise httpx.ConnectError("down")
        return _ok(messages=[_message(id=21)])

    polled: list[str] = []

    def events(request: httpx.Request) -> httpx.Response:
        polled.append(request.url.params["queue_id"])
        raise asyncio.CancelledError

    server.on("GET", "/api/v1/messages", history)
    server.on("POST", "/api/v1/messages/flags", lambda r: _ok())
    server.on("GET", "/api/v1/events", events)
    adapter, heard = await _started(server)

    with pytest.raises(asyncio.CancelledError):
        await adapter._listen()

    assert len(server.sent("POST", "/api/v1/register")) == 2
    assert [m.message_ref for m in heard] == ["21"]
    assert polled == ["q2"]


async def test_turning_listening_on_after_start_starts_hearing(server: Zulip) -> None:
    server.on("POST", "/api/v1/register", lambda r: _ok(queue_id="q", last_event_id=-1))
    server.on("GET", "/api/v1/messages", lambda r: _ok(messages=[]))
    server.on("GET", "/api/v1/events", lambda r: _ok(events=[]))
    adapter, _ = await _started(server)
    assert adapter._listener is None

    adapter.set_listening(True)
    listener = adapter._listener
    assert listener is not None
    adapter.set_listening(False)
    assert adapter._listener is None
    with pytest.raises(asyncio.CancelledError):
        await listener
    await adapter.stop()


async def test_a_start_that_fails_closes_its_client(server: Zulip) -> None:
    server.on(
        "GET",
        "/api/v1/users/me",
        lambda r: httpx.Response(
            401, json={"result": "error", "code": "UNAUTHORIZED", "msg": "no"}
        ),
    )
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    every_sender_an_agent(adapter)
    adapter.set_outbound_policy(OutboundPolicy.parse(""))

    async def ignore(item: Any) -> None:
        return None

    with pytest.raises(ZulipError):
        await adapter.start(ignore, ignore, ignore, ignore, ignore)
    assert adapter._http is not None
    assert adapter._http.is_closed


async def test_verification_connects_through_the_policy_it_is_given(
    server: Zulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = zulip._client
    policies: list[OutboundPolicy] = []

    def recording(
        config: ZulipConnectionConfig, policy: OutboundPolicy
    ) -> httpx.AsyncClient:
        policies.append(policy)
        return built(config, policy)

    monkeypatch.setattr(zulip, "_client", recording)
    policy = OutboundPolicy.parse("10.0.0.0/8")
    await ZulipAdapter.verify_credentials(CONFIG, outbound_policy=policy)
    assert policies == [policy]


async def test_verification_refuses_a_server_the_policy_does_not_allow() -> None:
    """Not monkeypatched: the real guarded client refuses the address before
    connecting, so the API key never leaves."""
    with pytest.raises(BridgeCredentialError, match="Switch may not connect"):
        await ZulipAdapter.verify_credentials(
            {**CONFIG, "server_url": "https://169.254.169.254"},
            outbound_policy=OutboundPolicy.parse(""),
        )


def test_the_api_client_is_held_to_the_outbound_policy() -> None:
    policy = OutboundPolicy.parse("10.0.0.0/8")
    client = zulip._client(ZulipConnectionConfig.model_validate(CONFIG), policy)
    assert isinstance(client, GuardedAsyncClient)
    assert client.policy is policy


async def test_the_api_client_refuses_a_link_local_server() -> None:
    config = ZulipConnectionConfig.model_validate(
        {**CONFIG, "server_url": "https://169.254.169.254"}
    )
    async with zulip._client(config, OutboundPolicy.parse("")) as client:
        with pytest.raises(OutboundURLRefused):
            await client.get("/api/v1/users/me")


async def test_the_api_is_not_called_before_start() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    every_sender_an_agent(adapter)
    with pytest.raises(RuntimeError, match="before it started"):
        await adapter._call("GET", "/api/v1/users/me")


# ── Outbound ─────────────────────────────────────────────────────────────────


async def test_an_agent_answers_in_its_threads_topic_under_its_name(
    server: Zulip,
) -> None:
    server.on(
        "GET",
        "/api/v1/messages/12",
        lambda r: _ok(message={"id": 12, "subject": "deploys"}),
    )
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=30))
    adapter, _ = await _started(server)

    ref = await adapter.send_message(str(STREAM_ID), "helper", "Deployed **v2**.", "12")

    assert ref == "30"
    [posted] = server.sent("POST", "/api/v1/messages")
    assert _form(posted) == {
        "type": "stream",
        "to": str(STREAM_ID),
        "topic": "deploys",
        "content": "**helper (AI agent):** Deployed **v2**.",
    }


async def test_a_post_outside_any_thread_starts_a_topic_named_by_its_first_line(
    server: Zulip,
) -> None:
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=31))
    adapter, _ = await _started(server)

    await adapter.send_message(str(STREAM_ID), "helper", "\n**Deploy** finished\nok")
    await adapter.send_message(str(STREAM_ID), "helper", "Nightly report")
    await adapter.send_message(str(STREAM_ID), "helper", "x" * 80)
    await adapter.send_message(str(STREAM_ID), "helper", "**  **")

    topics = [_form(r)["topic"] for r in server.sent("POST", "/api/v1/messages")]
    assert topics == [
        "Deploy finished",
        "Nightly report",
        "x" * 59 + "…",
        NEW_CONVERSATION_TOPIC,
    ]


async def test_a_long_post_is_split_at_a_line_and_answers_with_its_first_part(
    server: Zulip,
) -> None:
    ids = iter([40, 41])
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=next(ids)))
    adapter, _ = await _started(server)
    adapter._message_limit = 61

    ref = await adapter.send_message(
        str(STREAM_ID), "helper", "a" * 30 + "\n" + "b" * 30
    )

    assert ref == "40"
    parts = [_form(r)["content"] for r in server.sent("POST", "/api/v1/messages")]
    assert parts == ["**helper (AI agent):** " + "a" * 30, "b" * 30]


async def test_a_mass_mention_notifies_nobody_unless_the_post_is_room_wide(
    server: Zulip,
) -> None:
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=50))
    adapter, _ = await _started(server)

    await adapter.send_message(str(STREAM_ID), "helper", "ping @**all**")
    await adapter.send_message(
        str(STREAM_ID), "helper", "ping @**all**", room_wide_mention=True
    )

    first, second = (
        _form(r)["content"] for r in server.sent("POST", "/api/v1/messages")
    )
    assert "@**all**" not in first
    assert "@**all**" in second


async def test_a_person_or_group_mention_an_agent_wrote_notifies_nobody(
    server: Zulip,
) -> None:
    # Switch writes `@**…**` for nobody but the app, so one naming a person
    # or a user group came from text the agent echoed.
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=50))
    adapter, _ = await _started(server)

    await adapter.send_message(
        str(STREAM_ID),
        "helper",
        adapter.translate_outbound(
            "cc @**Org Owner** @**Org Owner|8** @*oncall*, quietly @_**Test Person**"
        ),
    )

    [request] = server.sent("POST", "/api/v1/messages")
    content = _form(request)["content"]
    assert "@**Org Owner**" not in content
    assert "@**Org Owner|8**" not in content
    assert "@*oncall*" not in content
    assert "@\u200b**Org Owner**" in content
    assert "@_**Test Person**" in content


async def test_a_refusal_part_way_through_a_long_post_says_so_and_raises(
    server: Zulip,
) -> None:
    answers = iter(
        [
            _ok(id=50),
            httpx.Response(
                400,
                json={"result": "error", "code": "BAD_REQUEST", "msg": "Not allowed"},
            ),
        ]
    )
    server.on("POST", "/api/v1/messages", lambda r: next(answers, _ok(id=99)))
    server.on(
        "GET", "/api/v1/messages/30", lambda r: _ok(message={"subject": "deploys"})
    )
    adapter, _ = await _started(server)

    with pytest.raises(MessagePartlySent) as raised:
        await adapter.send_message(
            str(STREAM_ID),
            "helper",
            "\n".join("word " * 20 for _ in range(500)),
            thread_root_id="30",
        )

    partial = raised.value
    assert (partial.first_ref, partial.delivered) == ("50", 1)
    notice = _form(server.sent("POST", "/api/v1/messages")[-1])
    assert notice["content"] == (
        f"_Only 1 of {partial.total} parts of this message could be delivered; "
        "Zulip refused the rest._"
    )
    assert notice["topic"] == "deploys"


def test_the_apps_own_mention_in_a_notice_still_reads_as_one() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    every_sender_an_agent(adapter)
    adapter._bot_name = "Switch"

    text = adapter.translate_outbound(
        f"!set-alias @agent_name {adapter.render_app_mention('Switch')}"
    )

    assert text == "!set-alias @agent_name @**Switch**"


async def test_an_edit_and_a_delete_reach_the_message(server: Zulip) -> None:
    server.on("PATCH", "/api/v1/messages/30", lambda r: _ok())
    server.on("DELETE", "/api/v1/messages/30", lambda r: _ok())
    adapter, _ = await _started(server)

    await adapter.update_message(str(STREAM_ID), "30", "Deployed v3.")
    await adapter.delete_message(str(STREAM_ID), "30")

    assert _form(server.sent("PATCH", "/api/v1/messages/30")[0]) == {
        "content": "Deployed v3."
    }
    assert len(server.sent("DELETE", "/api/v1/messages/30")) == 1


async def test_a_redrawn_card_keeps_the_agents_name_and_defuses_mass_mentions(
    server: Zulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.on("PATCH", "/api/v1/messages/30", lambda r: _ok())
    adapter, _ = await _started(server)
    card = RequestCard(open_request(), RequestReference(token="tok-1", handle="R7"))
    monkeypatch.setattr(adapter, "rich_fallback_text", lambda content: "ping @**all**")

    await adapter.update_rich(str(STREAM_ID), "helper", "30", card, None)

    edited = _form(server.sent("PATCH", "/api/v1/messages/30")[0])["content"]
    assert edited.startswith("**helper (AI agent):** ")
    assert "@**all**" not in edited


async def test_a_redraw_zulip_refuses_is_reported(server: Zulip) -> None:
    server.on(
        "PATCH",
        "/api/v1/messages/30",
        lambda r: httpx.Response(
            400, json={"result": "error", "code": "BAD_REQUEST", "msg": "too old"}
        ),
    )
    adapter, _ = await _started(server)
    card = RequestCard(open_request(), RequestReference(token="tok-1", handle="R7"))

    with pytest.raises(RichContentFailed, match="too old"):
        await adapter.update_rich(str(STREAM_ID), "helper", "30", card, None)


async def test_an_edit_too_long_for_one_message_is_cut_visibly(
    server: Zulip, caplog: pytest.LogCaptureFixture
) -> None:
    server.on("PATCH", "/api/v1/messages/30", lambda r: _ok())
    adapter, _ = await _started(server)
    adapter._message_limit = 100

    with caplog.at_level(logging.WARNING):
        await adapter.update_message(str(STREAM_ID), "30", "a" * 150)

    edited = _form(server.sent("PATCH", "/api/v1/messages/30")[0])["content"]
    assert len(edited) == 100
    assert edited.endswith(EDIT_CUT_MARKER)
    assert "cut to fit" in caplog.text


async def test_people_are_added_by_user_id_and_those_refused_are_named(
    server: Zulip,
) -> None:
    def subscribe(request: httpx.Request) -> httpx.Response:
        if json.loads(_form(request)["principals"]) == [99]:
            return httpx.Response(
                400,
                json={"result": "error", "code": "BAD_REQUEST", "msg": "No such user"},
            )
        return _ok()

    server.on("POST", "/api/v1/users/me/subscriptions", subscribe)
    adapter, _ = await _started(server)

    left_out = await adapter.add_users_to_channel(
        str(STREAM_ID), ["Test Person", "Gone"], ["9", "99"]
    )

    assert left_out == ["99"]


def _members(request: httpx.Request) -> httpx.Response:
    hidden = {"delivery_email": None, "is_active": True}
    return _ok(
        members=[
            {"user_id": 8, "full_name": "Org Owner", "is_bot": False, **hidden},
            {
                "user_id": PERSON_ID,
                "full_name": "Test Person",
                "is_bot": False,
                **hidden,
            },
            {"user_id": 11, "full_name": "Test Bot", "is_bot": True, **hidden},
            {
                "user_id": 12,
                "full_name": "Test Leaver",
                "is_bot": False,
                "delivery_email": None,
                "is_active": False,
            },
        ]
    )


async def test_people_are_found_by_part_of_their_name_as_relayed(
    server: Zulip,
) -> None:
    server.on("GET", "/api/v1/users", _members)
    adapter, _ = await _started(server)

    found = await adapter.search_directory_users("test p")

    assert [(user.external_user_id, user.username, user.email) for user in found] == [
        (str(PERSON_ID), "Test Person", None)
    ]


async def test_bots_and_deactivated_people_are_not_offered(server: Zulip) -> None:
    server.on("GET", "/api/v1/users", _members)
    adapter, _ = await _started(server)

    found = await adapter.search_directory_users("test")

    assert [user.display_name for user in found] == ["Test Person"]


async def test_an_empty_search_asks_zulip_nothing(server: Zulip) -> None:
    adapter, _ = await _started(server)

    assert await adapter.search_directory_users("  ") == []
    assert server.sent("GET", "/api/v1/users") == []


async def test_a_directory_zulip_refuses_is_reported_in_its_words(
    server: Zulip,
) -> None:
    server.on(
        "GET",
        "/api/v1/users",
        lambda r: httpx.Response(
            400,
            json={"result": "error", "code": "BAD_REQUEST", "msg": "Not allowed"},
        ),
    )
    adapter, _ = await _started(server)

    with pytest.raises(BridgeOperationError, match="Not allowed"):
        await adapter.search_directory_users("test")


# ── Files ────────────────────────────────────────────────────────────────────


async def test_a_file_is_uploaded_and_posted_as_a_link(server: Zulip) -> None:
    server.on(
        "POST",
        "/api/v1/user_uploads",
        lambda r: _ok(url="/user_uploads/2/ab/report.pdf"),
    )
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=60))
    adapter, _ = await _started(server)

    ref = await adapter.send_attachment(
        str(STREAM_ID),
        "helper",
        "report.pdf",
        "application/pdf",
        b"%PDF",
        caption="Here it is.",
    )

    assert ref == "60"
    assert b"report.pdf" in server.sent("POST", "/api/v1/user_uploads")[0].content
    content = _form(server.sent("POST", "/api/v1/messages")[0])["content"]
    assert (
        content
        == "**helper (AI agent):** Here it is.\n[report.pdf](/user_uploads/2/ab/report.pdf)"
    )


async def test_a_file_zulip_will_not_take_is_named_with_its_reason(
    server: Zulip,
) -> None:
    server.on(
        "POST",
        "/api/v1/user_uploads",
        lambda r: httpx.Response(
            400,
            json={"result": "error", "code": "BAD_REQUEST", "msg": "File too large"},
        ),
    )
    server.on("POST", "/api/v1/messages", lambda r: _ok(id=61))
    adapter, _ = await _started(server)

    await adapter.send_attachment(
        str(STREAM_ID), "helper", "huge.bin", "application/octet-stream", b"x"
    )

    content = _form(server.sent("POST", "/api/v1/messages")[0])["content"]
    assert "huge.bin" in content and "File too large" in content


async def test_a_linked_upload_is_relayed_with_the_message(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    server.on(
        "GET",
        "/api/v1/user_uploads/2/ab/notes.txt",
        lambda r: _ok(url="/user_uploads/temporary/t1"),
    )
    server.on(
        "GET",
        "/user_uploads/temporary/t1",
        lambda r: httpx.Response(
            302, headers={"location": "https://files.example.net/obj/t1"}
        ),
    )
    server.on(
        "GET",
        "/obj/t1",
        lambda r: httpx.Response(
            200,
            content=b"hello",
            headers={"content-type": 'text/plain; charset="ascii"'},
        ),
    )
    adapter, heard = await _started(server)

    await adapter._relay(
        _message(content="see [notes.txt](/user_uploads/2/ab/notes.txt)"), []
    )

    [file] = heard[0].attachments
    assert (file.filename, file.mimetype, file.data) == (
        "notes.txt",
        "text/plain",
        b"hello",
    )
    assert heard[0].attachment_failures == []
    [grant] = server.sent("GET", "/user_uploads/temporary/t1")
    assert str(grant.url) == f"{SERVER}/user_uploads/temporary/t1"
    for download in (grant, *server.sent("GET", "/obj/t1")):
        assert "authorization" not in download.headers


async def test_a_linked_upload_too_large_to_relay_is_reported_not_dropped(
    server: Zulip,
) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    server.on(
        "GET",
        "/api/v1/user_uploads/2/ab/big.bin",
        lambda r: _ok(url="/user_uploads/temporary/t2"),
    )
    server.on(
        "GET",
        "/user_uploads/temporary/t2",
        lambda r: httpx.Response(200, content=b"x" * 2048),
    )
    adapter, heard = await _started(server)
    adapter.set_max_attachment_bytes(1024)

    await adapter._relay(_message(content="[big.bin](/user_uploads/2/ab/big.bin)"), [])

    assert heard[0].attachments == []
    [failure] = heard[0].attachment_failures
    assert failure.filename == "big.bin"


@pytest.mark.parametrize(
    "path",
    [
        "2/ab/../../users/me",
        "../api/v1/users/me",
        "2/ab/..",
        "2/ab/x%2F..%2Fy",
        "2/ab/%2e%2e",
        "2/ab/notes.txt?x=1",
        "ab/cd/notes.txt",
        "2/notes.txt",
    ],
)
async def test_a_link_that_is_not_a_zulip_upload_is_reported_and_not_fetched(
    server: Zulip, path: str
) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    adapter, heard = await _started(server)

    await adapter._relay(_message(content=f"see [notes.txt](/user_uploads/{path})"), [])

    assert heard[0].attachments == []
    [failure] = heard[0].attachment_failures
    assert failure.filename == "notes.txt"
    assert "not a Zulip upload" in failure.reason
    assert not [r for r in server.requests if "user_uploads" in r.url.path]


async def test_an_upload_with_an_encoded_name_is_fetched(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    server.on(
        "GET",
        "/api/v1/user_uploads/2/AbC_d-9/café.txt",
        lambda r: _ok(url="/user_uploads/temporary/t3"),
    )
    server.on(
        "GET",
        "/user_uploads/temporary/t3",
        lambda r: httpx.Response(200, content=b"hi"),
    )
    adapter, heard = await _started(server)

    await adapter._relay(
        _message(content="[café.txt](/user_uploads/2/AbC_d-9/caf%C3%A9.txt)"), []
    )

    assert heard[0].attachment_failures == []
    [file] = heard[0].attachments
    assert file.data == b"hi"


# ── Work marks ───────────────────────────────────────────────────────────────


async def test_work_marks_are_reactions_and_a_mark_already_as_asked_is_fine(
    server: Zulip,
) -> None:
    def react(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and _form(request)["emoji_name"] == "hourglass":
            return httpx.Response(
                400,
                json={
                    "result": "error",
                    "code": "REACTION_ALREADY_EXISTS",
                    "msg": "exists",
                },
            )
        return _ok()

    server.on("POST", "/api/v1/messages/15/reactions", react)
    server.on("DELETE", "/api/v1/messages/15/reactions", react)
    adapter, _ = await _started(server)

    await adapter.mark_activity(
        str(STREAM_ID), "15", agent_name="helper", mark="working", on=True
    )
    await adapter.mark_activity(
        str(STREAM_ID), "15", agent_name="helper", mark="queued", on=True
    )
    await adapter.mark_activity(
        str(STREAM_ID), "15", agent_name="helper", mark="working", on=False
    )

    assert [
        _form(r)["emoji_name"]
        for r in server.sent("POST", "/api/v1/messages/15/reactions")
    ] == [
        "eyes",
        "hourglass",
    ]
    assert (
        server.sent("DELETE", "/api/v1/messages/15/reactions")[0].url.params[
            "emoji_name"
        ]
        == "eyes"
    )


async def test_a_mark_zulip_refuses_is_refused_for_good(server: Zulip) -> None:
    server.on(
        "POST",
        "/api/v1/messages/15/reactions",
        lambda r: httpx.Response(
            400,
            json={
                "result": "error",
                "code": "BAD_REQUEST",
                "msg": "Invalid message(s)",
            },
        ),
    )
    adapter, _ = await _started(server)

    with pytest.raises(ActivityMarkRefused, match="Invalid message"):
        await adapter.mark_activity(
            str(STREAM_ID), "15", agent_name="helper", mark="working", on=True
        )


# ── Cards ────────────────────────────────────────────────────────────────────


async def test_a_card_names_whoever_answered_it_as_zulip_does(server: Zulip) -> None:
    server.on("GET", "/api/v1/messages", _topic_rooted_at(15))
    adapter, _ = await _started(server)
    await adapter._relay(_message(content="R7 1"), [])
    request = open_request()
    reference = RequestReference(token="tok-1", handle="R7")

    drawn = adapter.rich_fallback_text(
        RequestCard(request, reference, responder_external_id=str(PERSON_ID))
    )

    assert drawn == request_summary(
        request,
        reference,
        escape=adapter._rich_escape,
        limit=adapter.rich_fallback_limit(),
        markup=adapter.rich_markup(),
        responder=f"@_**Test Person|{PERSON_ID}**",
        unavailable_reason=None,
    )


async def test_a_card_answered_by_someone_not_seen_here_keeps_the_base_text(
    server: Zulip,
) -> None:
    adapter, _ = await _started(server)
    card = RequestCard(
        open_request(),
        RequestReference(token="tok-1", handle="R7"),
        responder_external_id="77",
    )

    assert adapter.rich_fallback_text(card) == PlatformAdapter.rich_fallback_text(
        adapter, card
    )
