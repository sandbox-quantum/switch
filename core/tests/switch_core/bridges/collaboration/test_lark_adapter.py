"""The Lark adapter against a recorded-shape Lark Open API.

Lark is stood in for by an `httpx.MockTransport` that answers the calls the
adapter makes, the way Lark's docs say it answers them (`{"code", "msg",
"data"}`), and records what it was sent. The event socket is not involved:
events are handed to the adapter as the socket hands them over
(`test_lark_socket.py` covers the socket itself).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.lark.adapter import (
    LarkAdapter,
    LarkConnectionConfig,
)
from switch_core.bridges.collaboration.lark.client import LarkApiError
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    InboundAppJoin,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundUserJoin,
)
from switch_core.bridges.collaboration.session.renderers import (
    RequestReference,
    position_action,
)
from switch_core.outbound import OutboundPolicy

from .agent_senders import every_sender_an_agent
from .session_fixtures import _item, _turn, open_request

APP_ID = "cli_test"
BOT = "ou_bot"
ADA = "ou_ada"
OTHER_APP = "cli_other"
GROUP = "oc_group"
DM = "oc_dm"
HOST = "https://open.larksuite.com"


def _ok(data: dict[str, Any] | None = None, **top: Any) -> httpx.Response:
    return httpx.Response(
        200, json={"code": 0, "msg": "success", "data": data or {}, **top}
    )


def _refused(code: int, msg: str = "refused", status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "msg": msg})


class FakeLark:
    """Enough of open.larksuite.com for the adapter, and a record of what it sent."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {
            ADA: {"open_id": ADA, "name": "Ada L", "email": "ada@example.com"},
        }
        self.chats: dict[str, dict[str, Any]] = {
            GROUP: {"name": "Payments", "chat_mode": "group", "chat_type": "private"},
            DM: {"name": "", "chat_mode": "p2p"},
        }
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.reactions: dict[str, list[dict[str, Any]]] = {}
        self.sent: list[tuple[str, str, Any, dict[str, str]]] = []
        self.refusals: dict[tuple[str, str], list[httpx.Response]] = {}
        self.tokens_bought = 0
        self.secret = "secret-test"
        self._next = 0

    def refuse(self, method: str, path: str, *responses: httpx.Response) -> None:
        self.refusals.setdefault((method, path), []).extend(responses)

    def calls(self, method: str, path: str) -> list[Any]:
        return [body for m, p, body, _ in self.sent if m == method and p == path]

    def posted(self) -> list[dict[str, Any]]:
        """Every message the app sent, new or as a reply, with its content read."""
        found = []
        for method, path, body, params in self.sent:
            if method == "POST" and (
                path == "/open-apis/im/v1/messages" or path.endswith("/reply")
            ):
                found.append(
                    {
                        **body,
                        "content": json.loads(body["content"]),
                        "reply_to": path.split("/")[-2]
                        if path.endswith("/reply")
                        else None,
                        "params": params,
                    }
                )
        return found

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}_{self._next}"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        params = dict(request.url.params)
        body: Any = None
        if request.content and "json" in request.headers.get("content-type", ""):
            body = json.loads(request.content)
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            self.tokens_bought += 1
            if body["app_secret"] != self.secret:
                return httpx.Response(
                    200, json={"code": 10014, "msg": "app secret invalid"}
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "tenant_access_token": f"t-{self.tokens_bought}",
                    "expire": 7200,
                },
            )
        assert request.headers["authorization"].startswith("Bearer t-")
        self.sent.append((method, path, body, params))
        for (refused_method, prefix), queue in self.refusals.items():
            if refused_method == method and path.startswith(prefix) and queue:
                return queue.pop(0)
        return self._answer(method, path, params, body)

    def _answer(
        self, method: str, path: str, params: dict[str, str], body: Any
    ) -> httpx.Response:
        im = "/open-apis/im/v1"
        if path == "/open-apis/bot/v3/info":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "bot": {"open_id": BOT, "app_name": "Switch"},
                },
            )
        if path.startswith("/open-apis/contact/v3/users/batch_get_id"):
            return _ok(
                {
                    "user_list": [
                        {"email": e, "user_id": u["open_id"]}
                        for e in body["emails"]
                        for u in self.users.values()
                        if u.get("email") == e
                    ]
                }
            )
        if path.startswith("/open-apis/contact/v3/users/"):
            user = self.users.get(path.rsplit("/", 1)[1])
            return _ok({"user": user}) if user else _refused(41050, "no user authority")
        if path == f"{im}/chats" and method == "POST":
            chat_id = self._id("oc_new")
            self.chats[chat_id] = {**body, "chat_id": chat_id}
            return _ok(self.chats[chat_id])
        if path.endswith("/members") and method == "POST":
            return _ok({"invalid_id_list": [], "not_existed_id_list": []})
        if path.endswith("/members") and method == "DELETE":
            return _ok({"invalid_id_list": []})
        if path.startswith(f"{im}/chats/"):
            chat = self.chats.get(path.rsplit("/", 1)[1])
            return _ok(chat) if chat else _refused(232011, "no chat")
        if path == f"{im}/messages" and method == "GET":
            return _ok(
                {
                    "items": self.history.get(params["container_id"], []),
                    "has_more": False,
                }
            )
        if (path == f"{im}/messages" or path.endswith("/reply")) and method == "POST":
            chat = (
                body.get("receive_id")
                if params.get("receive_id_type") == "chat_id"
                else DM
            )
            return _ok({"message_id": self._id("om_sent"), "chat_id": chat})
        if "/reactions" in path:
            message_id = path.split("/")[5]
            mine = self.reactions.setdefault(message_id, [])
            if method == "GET":
                return _ok(
                    {
                        "items": [
                            r
                            for r in mine
                            if r["reaction_type"]["emoji_type"]
                            == params.get("reaction_type")
                        ]
                    }
                )
            if method == "POST":
                mine.append(
                    {
                        "reaction_id": self._id("r"),
                        "operator": {"operator_id": APP_ID, "operator_type": "app"},
                        "reaction_type": body["reaction_type"],
                    }
                )
                return _ok({})
            if method == "DELETE":
                reaction_id = path.rsplit("/", 1)[1]
                self.reactions[message_id] = [
                    r for r in mine if r["reaction_id"] != reaction_id
                ]
                return _ok({})
        if "/resources/" in path:
            return httpx.Response(
                200,
                content=b"PNGDATA",
                headers={
                    "content-type": "image/png",
                    "content-disposition": 'attachment; filename="shot.png"',
                },
            )
        if path == f"{im}/images":
            return _ok({"image_key": "img_up"})
        if path == f"{im}/files":
            return _ok({"file_key": "file_up"})
        if path.startswith(f"{im}/messages/") and method in ("PUT", "PATCH", "DELETE"):
            return _ok({})
        return _refused(404, f"no fake for {method} {path}", status=404)


class Inbox:
    def __init__(self) -> None:
        self.messages: list[InboundMessage] = []
        self.commands: list[InboundCommand] = []
        self.presses: list[InboundInteraction] = []
        self.joins: list[Any] = []

    async def message(self, event: InboundMessage) -> None:
        self.messages.append(event)

    async def command(self, event: InboundCommand) -> None:
        self.commands.append(event)

    async def press(self, event: InboundInteraction) -> None:
        self.presses.append(event)

    async def join(self, event: Any) -> None:
        self.joins.append(event)


@pytest.fixture
def lark() -> FakeLark:
    return FakeLark()


def _config(**overrides: str) -> LarkConnectionConfig:
    return LarkConnectionConfig.model_validate(
        {"app_id": APP_ID, "app_secret": "secret-test", **overrides}
    )


async def _started(
    lark: FakeLark, *, presses: bool = True
) -> tuple[LarkAdapter, Inbox]:
    adapter = LarkAdapter(
        config=_config(), http=httpx.AsyncClient(transport=httpx.MockTransport(lark))
    )
    every_sender_an_agent(adapter)
    inbox = Inbox()
    if presses:
        adapter.set_interaction_handler(inbox.press)
    adapter.set_listening(False)  # no socket here; events are handed in
    await adapter.start(
        inbox.message, inbox.command, inbox.join, inbox.join, inbox.join
    )
    return adapter, inbox


def _receive(
    text: str,
    *,
    message_id: str = "om_1",
    chat_id: str = GROUP,
    chat_type: str = "group",
    sender: str = ADA,
    sender_type: str = "user",
    mentions: list[dict[str, Any]] | None = None,
    root_id: str | None = None,
    message_type: str = "text",
    content: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An `im.message.receive_v1` event as the socket hands it over."""
    message: dict[str, Any] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": json.dumps(content if content is not None else {"text": text}),
        "mentions": mentions or [],
        "create_time": "1700000000000",
    }
    if root_id:
        message["root_id"] = root_id
        message["parent_id"] = root_id
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"ev-{message_id}",
            "event_type": "im.message.receive_v1",
        },
        "event": {
            "sender": {"sender_id": {"open_id": sender}, "sender_type": sender_type},
            "message": message,
        },
    }


BOT_MENTION = {"key": "@_user_1", "id": {"open_id": BOT}, "name": "Switch"}


def _card(**kwargs: Any) -> RequestCard:
    return RequestCard(
        open_request(), RequestReference(token="tok-1", handle="R7"), **kwargs
    )


# ── Connecting ───────────────────────────────────────────────────────────────


def test_the_app_id_is_taken_as_pasted_and_refused_when_it_cannot_be_one() -> None:
    assert _config(app_id="  cli_abc ").app_id == "cli_abc"
    assert _config().cloud == "lark"
    with pytest.raises(ValidationError, match="starts with cli_"):
        _config(app_id="1234")
    with pytest.raises(ValidationError, match="no spaces"):
        _config(app_secret="two words")
    with pytest.raises(ValidationError):
        _config(cloud="elsewhere")


async def test_a_rejected_secret_says_which_cloud_to_check(
    lark: FakeLark, monkeypatch: pytest.MonkeyPatch
) -> None:
    lark.secret = "the-real-one"
    real_client = httpx.AsyncClient

    def mocked(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(lark))

    monkeypatch.setattr(httpx, "AsyncClient", mocked)
    with pytest.raises(BridgeCredentialError, match="Lark or Feishu"):
        await LarkAdapter.verify_credentials(
            {"app_id": APP_ID, "app_secret": "wrong"},
            outbound_policy=OutboundPolicy.parse(""),
        )


async def test_feishu_apps_are_reached_on_feishu(lark: FakeLark) -> None:
    hosts: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return lark(request)

    adapter = LarkAdapter(
        config=_config(cloud="feishu"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(record)),
    )
    adapter.set_listening(False)
    inbox = Inbox()
    await adapter.start(
        inbox.message, inbox.command, inbox.join, inbox.join, inbox.join
    )
    assert set(hosts) == {"open.feishu.cn"}


def test_failures_are_classified_for_the_bridge_status() -> None:
    assert (
        LarkAdapter.classify_failure(LarkApiError("x", status=400, code=99991663))
        == "auth_failed"
    )
    assert (
        LarkAdapter.classify_failure(LarkApiError("x", status=400, code=99991672))
        == "config_invalid"
    )
    assert (
        LarkAdapter.classify_failure(LarkApiError("x", status=400, code=230002))
        == "platform_error"
    )
    assert LarkAdapter.classify_failure(ValueError("not ours")) is None


def test_one_connection_holds_an_app() -> None:
    assert LarkAdapter.claimed_workspace({"app_id": APP_ID}) == f"Lark app {APP_ID}"


async def test_a_token_lark_no_longer_takes_is_bought_again_once(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    bought = lark.tokens_bought
    lark.refuse("GET", "/open-apis/im/v1/chats/", _refused(99991663, "invalid token"))
    assert await adapter.get_channel_type(GROUP) == "channel_private"
    assert lark.tokens_bought == bought + 1


# ── Inbound ──────────────────────────────────────────────────────────────────


async def test_a_group_message_for_the_bot_reaches_the_room(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("@_user_1 fix the test", mentions=[BOT_MENTION]))
    [message] = inbox.messages
    assert message.channel_id == GROUP
    assert message.channel_type == "channel_private"
    assert message.channel_name == "Payments"
    assert message.sender_id == ADA
    assert message.sender_name == "ada"
    assert message.content == "fix the test"
    assert message.self_mention_token == "Switch"
    assert message.sender_is_app is False


async def test_naming_an_agent_routes_to_it_rather_than_to_the_room(
    lark: FakeLark,
) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("@_user_1 @coder fix it", mentions=[BOT_MENTION]))
    [message] = inbox.messages
    assert message.content == "@coder fix it"
    assert message.self_mention_token is None


async def test_a_direct_message_needs_no_mention(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("hello", chat_id=DM, chat_type="p2p"))
    [message] = inbox.messages
    assert message.channel_type == "direct"
    assert message.self_mention_token == "Switch"


async def test_a_reply_keeps_its_thread(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("top", message_id="om_root"))
    await adapter._on_event(_receive("reply", message_id="om_reply", root_id="om_root"))
    top, reply = inbox.messages
    assert top.root_id is None
    assert reply.root_id == "om_root"


async def test_the_same_message_delivered_twice_is_handed_on_once(
    lark: FakeLark,
) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("once"))
    await adapter._on_event(_receive("once"))
    assert len(inbox.messages) == 1


async def test_the_bots_own_posts_are_dropped_and_other_apps_are_marked(
    lark: FakeLark,
) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        _receive("mine", message_id="om_a", sender=BOT, sender_type="app")
    )
    await adapter._on_event(
        _receive("theirs", message_id="om_b", sender=OTHER_APP, sender_type="app")
    )
    [message] = inbox.messages
    assert message.content == "theirs"
    assert message.sender_is_app


async def test_a_command_is_a_command_and_a_path_is_not(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("!invite-agent @helper", message_id="om_c"))
    await adapter._on_event(_receive("/tmp/build failed", message_id="om_d"))
    [command] = inbox.commands
    assert command.command == "invite-agent"
    assert command.args == "@helper"
    assert [m.content for m in inbox.messages] == ["/tmp/build failed"]


async def test_an_image_is_downloaded_through_its_message(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        _receive(
            "",
            message_type="image",
            content={"image_key": "img_9"},
            chat_id=DM,
            chat_type="p2p",
        )
    )
    [message] = inbox.messages
    [attachment] = message.attachments
    assert (attachment.filename, attachment.mimetype, attachment.data) == (
        "shot.png",
        "image/png",
        b"PNGDATA",
    )
    [(_, path, _, params)] = [s for s in lark.sent if "/resources/" in s[1]]
    assert path == "/open-apis/im/v1/messages/om_1/resources/img_9"
    assert params == {"type": "image"}


async def test_a_press_on_a_card_is_an_answer_by_position(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        {
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": ADA},
                "action": {
                    "tag": "button",
                    "value": {"switch": "answer", "token": "tok-1", "position": "2"},
                },
                "context": {"open_message_id": "om_card", "open_chat_id": GROUP},
            },
        }
    )
    [press] = inbox.presses
    assert press.channel_id == GROUP
    assert press.sender_id == ADA
    assert press.sender_display_name == "Ada L"
    assert press.action_id == position_action(2)
    assert press.value == "tok-1"
    assert press.message_ref == "om_card"


async def test_a_press_on_somebody_elses_card_is_ignored(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        {
            "header": {"event_type": "card.action.trigger"},
            "event": {"operator": {"open_id": ADA}, "action": {"value": {"k": "v"}}},
        }
    )
    assert inbox.presses == []


async def test_the_bot_and_people_joining_a_group_are_reported(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        {
            "header": {"event_type": "im.chat.member.bot.added_v1"},
            "event": {
                "chat_id": GROUP,
                "name": "Payments",
                "operator_id": {"open_id": ADA},
            },
        }
    )
    await adapter._on_event(
        {
            "header": {"event_type": "im.chat.member.user.added_v1"},
            "event": {
                "chat_id": GROUP,
                "users": [{"name": "Ada L", "user_id": {"open_id": ADA}}],
            },
        }
    )
    app_join, user_join = inbox.joins
    assert isinstance(app_join, InboundAppJoin)
    assert app_join.added_by_external_user_id == ADA
    assert isinstance(user_join, InboundUserJoin)
    assert (user_join.external_user_id, user_join.external_username) == (ADA, "ada")


# ── Reading back ─────────────────────────────────────────────────────────────


def _history_item(
    message_id: str, text: str, *, sender: str = ADA, mentions: list[Any] | None = None
) -> dict[str, Any]:
    """A message as the message API lists it."""
    return {
        "message_id": message_id,
        "chat_id": GROUP,
        "msg_type": "text",
        "body": {"content": json.dumps({"text": text})},
        "mentions": mentions or [],
        "sender": {
            "id": sender,
            "id_type": "app_id" if sender.startswith("cli_") else "open_id",
            "sender_type": "app" if sender.startswith("cli_") else "user",
        },
    }


async def test_reading_back_takes_in_what_lark_would_have_delivered(
    lark: FakeLark,
) -> None:
    adapter, inbox = await _started(lark)
    lark.history[GROUP] = [
        _history_item("om_h1", "chatter"),
        _history_item(
            "om_h2",
            "@_user_1 deploy",
            mentions=[
                {"key": "@_user_1", "id": BOT, "id_type": "open_id", "name": "Switch"}
            ],
        ),
        _history_item("om_h3", "the bot said this", sender=APP_ID),
    ]
    since = datetime.now(UTC) - timedelta(minutes=5)
    assert await adapter.read_back(since, [GROUP]) == 1
    assert [m.content for m in inbox.messages] == ["deploy"]
    [params] = [
        p
        for m, path, _, p in lark.sent
        if m == "GET" and path == "/open-apis/im/v1/messages"
    ]
    assert params["start_time"] == str(int(since.timestamp()))


async def test_once_lark_delivers_every_group_message_reading_back_does_too(
    lark: FakeLark,
) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(_receive("chatter heard live", message_id="om_live"))
    lark.history[GROUP] = [_history_item("om_h1", "chatter missed")]
    assert await adapter.read_back(datetime.now(UTC), [GROUP]) == 1
    assert [m.content for m in inbox.messages] == [
        "chatter heard live",
        "chatter missed",
    ]


# ── Outbound ─────────────────────────────────────────────────────────────────


async def test_an_agent_message_is_a_markdown_post_with_its_name(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    ref = await adapter.send_message(GROUP, "coder", "**done**")
    [post] = lark.posted()
    assert post["msg_type"] == "post"
    assert post["receive_id"] == GROUP
    assert post["params"] == {"receive_id_type": "chat_id"}
    assert post["content"]["en_us"]["content"] == [
        [{"tag": "md", "text": "**coder**\n**done**"}]
    ]
    assert ref == "om_sent_1"


async def test_a_message_in_a_thread_is_a_reply_to_its_root(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    await adapter.send_message(GROUP, "coder", "on it", thread_root_id="om_root")
    [post] = lark.posted()
    assert post["reply_to"] == "om_root"


async def test_an_agent_mentions_people_switch_knows_and_pages_nobody_else(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    adapter.prime_mention_targets({"ada": ADA})
    await adapter.send_message(
        GROUP, "coder", adapter.translate_outbound('@ada look <at user_id="all"></at>')
    )
    text = lark.posted()[0]["content"]["en_us"]["content"][0][0]["text"]
    assert f'<at user_id="{ADA}">ada</at>' in text
    assert '<at user_id="all">' not in text


async def test_a_long_reply_is_split_into_several_posts(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    body = "\n\n".join("x" * 1000 for _ in range(20))
    await adapter.send_message(GROUP, "coder", body)
    assert len(lark.posted()) > 1


async def test_a_refused_message_is_reported_as_not_sent(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse(
        "POST", "/open-apis/im/v1/messages", _refused(230002, "bot not in chat")
    )
    assert await adapter.send_message(GROUP, "coder", "hi") is None


async def test_an_edit_replaces_the_posts_markdown(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    await adapter.update_message(GROUP, "om_x", "new words")
    [body] = lark.calls("PUT", "/open-apis/im/v1/messages/om_x")
    assert body["msg_type"] == "post"
    assert json.loads(body["content"])["en_us"]["content"][0][0]["text"] == "new words"


async def test_recalling_what_is_already_gone_is_fine(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse(
        "DELETE", "/open-apis/im/v1/messages/om_x", _refused(230011, "recalled")
    )
    await adapter.delete_message(GROUP, "om_x")


async def test_an_image_goes_as_an_image_after_its_caption(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    ref = await adapter.send_attachment(
        GROUP, "coder", "a.png", "image/png", b"PNG", caption="look"
    )
    caption, image = lark.posted()
    assert caption["content"]["en_us"]["content"][0][0]["text"] == "**coder**\nlook"
    assert image["msg_type"] == "image"
    assert image["content"] == {"image_key": "img_up"}
    assert ref == "om_sent_2"


async def test_a_private_notice_goes_to_the_person_alone(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    await adapter.notify_privately(
        channel_id=GROUP,
        channel_name="Payments",
        user_id=ADA,
        content="That was redacted.",
        thread_root_id=None,
    )
    [post] = lark.posted()
    assert post["params"] == {"receive_id_type": "open_id"}
    assert post["receive_id"] == ADA


# ── Reactions ────────────────────────────────────────────────────────────────


async def test_the_working_mark_is_put_on_once_and_taken_off(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    for _ in range(2):
        await adapter.mark_activity(
            GROUP, "om_q", agent_name="coder", mark="working", on=True
        )
    assert len(lark.reactions["om_q"]) == 1
    assert lark.reactions["om_q"][0]["reaction_type"] == {"emoji_type": "OnIt"}
    await adapter.mark_activity(
        GROUP, "om_q", agent_name="coder", mark="working", on=False
    )
    assert lark.reactions["om_q"] == []


async def test_a_reaction_lark_refuses_is_reported(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse(
        "GET", "/open-apis/im/v1/messages/om_q/reactions", _refused(231002, "no")
    )
    with pytest.raises(ActivityMarkRefused):
        await adapter.mark_activity(
            GROUP, "om_q", agent_name="coder", mark="working", on=True
        )


# ── Cards ────────────────────────────────────────────────────────────────────


async def test_a_request_is_a_shared_card_with_a_button_per_option(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    ref = await adapter.post_rich(GROUP, "coder", _card(notify_external_id=ADA))
    [post] = lark.posted()
    assert post["msg_type"] == "interactive"
    card = post["content"]
    assert card["schema"] == "2.0"
    assert card["config"]["update_multi"] is True
    assert card["header"]["title"]["content"] == "coder"
    markdown, *buttons = card["body"]["elements"]
    # A mention in a card notifies, so the person is named in the card itself.
    assert markdown["content"].startswith(f"<at id={ADA}></at>\n")
    assert buttons
    values = [b["behaviors"][0]["value"] for b in buttons]
    assert all(v["token"] == "tok-1" for v in values)
    assert [v["position"] for v in values] == [
        str(n) for n in range(1, len(values) + 1)
    ]
    assert ref == "om_sent_1"


async def test_a_card_where_a_press_cannot_land_has_no_buttons(lark: FakeLark) -> None:
    adapter, _ = await _started(lark, presses=False)
    await adapter.post_rich(GROUP, "coder", _card())
    assert len(lark.posted()[0]["content"]["body"]["elements"]) == 1


async def test_a_turn_status_is_a_card_redrawn_only_when_it_changes(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    running = TurnActivity([_item()], _turn("running"))
    ref = await adapter.post_rich(GROUP, "coder", running)
    await adapter.update_rich(GROUP, "coder", ref, running, None)
    assert lark.calls("PATCH", f"/open-apis/im/v1/messages/{ref}") == []
    for status in ("running", "completed"):
        await adapter.update_rich(
            GROUP,
            "coder",
            ref,
            TurnActivity([_item()], _turn(status), elapsed_seconds=90),
            None,
        )
    [first, final] = lark.calls("PATCH", f"/open-apis/im/v1/messages/{ref}")
    assert json.loads(final["content"])["config"]["update_multi"] is True


async def test_a_throttled_card_is_handed_back_to_be_retried(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse(
        "POST", "/open-apis/im/v1/messages", _refused(230020, "frequency limit")
    )
    with pytest.raises(RichContentThrottled):
        await adapter.post_rich(GROUP, "coder", _card())


async def test_a_refused_card_is_a_rich_content_failure(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse("POST", "/open-apis/im/v1/messages", _refused(230099, "bad card"))
    with pytest.raises(RichContentFailed):
        await adapter.post_rich(GROUP, "coder", _card())


async def test_a_card_lark_may_have_taken_is_not_called_a_refusal(
    lark: FakeLark,
) -> None:
    adapter, _ = await _started(lark)
    lark.refuse(
        "POST", "/open-apis/im/v1/messages", _refused(0, "bad gateway", status=502)
    )
    with pytest.raises(LarkApiError):
        await adapter.post_rich(GROUP, "coder", _card())


# ── Chats and people ─────────────────────────────────────────────────────────


async def test_a_new_group_is_private_unless_asked_otherwise(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    created = await adapter.create_channel(
        "deploys", "Where we ship", channel_type="channel_private"
    )
    [body] = lark.calls("POST", "/open-apis/im/v1/chats")
    assert body["chat_type"] == "private"
    assert body["description"] == "Where we ship"
    assert created.name == "deploys"


async def test_deleting_a_room_takes_the_bot_out_of_the_group(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    outcome = await adapter.retire_channel(GROUP)
    assert outcome.outcome == "left"
    [(_, _, body, params)] = [s for s in lark.sent if s[0] == "DELETE"]
    assert params == {"member_id_type": "app_id"}
    assert body == {"id_list": [APP_ID]}


async def test_a_bot_already_out_of_the_group_has_left(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    lark.refuse("DELETE", f"/open-apis/im/v1/chats/{GROUP}/members", _refused(230002))
    assert (await adapter.retire_channel(GROUP)).outcome == "left"


async def test_people_are_found_by_email(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    [user] = await adapter.search_directory_users("ada@example.com")
    assert (user.external_user_id, user.username, user.display_name, user.email) == (
        ADA,
        "ada",
        "Ada L",
        "ada@example.com",
    )


async def test_a_name_finds_only_people_switch_has_seen(lark: FakeLark) -> None:
    adapter, _ = await _started(lark)
    assert await adapter.search_directory_users("ada") == []
    await adapter._on_event(_receive("hi", chat_id=DM, chat_type="p2p"))
    [user] = await adapter.search_directory_users("ada")
    assert user.external_user_id == ADA


async def test_someone_lark_will_not_describe_is_named_by_id(lark: FakeLark) -> None:
    adapter, inbox = await _started(lark)
    await adapter._on_event(
        _receive("hi", sender="ou_stranger", chat_id=DM, chat_type="p2p")
    )
    assert inbox.messages[0].sender_name == "ou_stranger"
    assert adapter.is_placeholder_username("ou_stranger")
