"""A Zulip server in memory, answering at the HTTP transport.

One fake for the adapter's unit tests and its property. It keeps what the
adapter relies on: users and bots, channels and who is in them, messages
with topics and general chat, the bot's unread flags, event queues that
block briefly, answer with heartbeats and can expire, reactions, polls and
their votes, uploads, the organization's settings, and the rate limit.
People act through its methods (`post`, `dm`, `vote`, ...), which deliver
events to every open queue as Zulip would.

Shapes follow Zulip's API at feature level 530; ids, names, addresses and the
key are made up.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from switch_core.bridges.collaboration.models import (
    InboundAgentJoin,
    InboundAppJoin,
    InboundChannelRemoved,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundReaction,
    InboundUserJoin,
    InboundUserLeave,
)
from switch_core.bridges.collaboration.zulip import client as zulip_client
from switch_core.bridges.collaboration.zulip.adapter import EVENT_TYPES, ZulipAdapter
from switch_core.bridges.collaboration.zulip.config import ZulipConnectionConfig
from switch_core.outbound import OutboundPolicy

from .agent_senders import every_sender_an_agent

SERVER = "https://zulip.example.com"
BOT_EMAIL = "switch-bot@zulip.example.com"
API_KEY = "placeholder-api-key"
BOT_ID = 10
BOT_NAME = "Switch"
OWNER_ID = 8
OWNER_EMAIL = "owner@zulip.example.com"
OWNER_KEY = "placeholder-owner-key"
NOTIFICATION_BOT_ID = 2
CONFIG: dict[str, object] = {
    "server_url": SERVER,
    "bot_email": BOT_EMAIL,
    "api_key": API_KEY,
}
#: `CONFIG` with the bot's owner as the agent bots owner, who makes a bot for
#: each agent.
OWNER_CONFIG: dict[str, object] = {
    **CONFIG,
    "owner_email": OWNER_EMAIL,
    "owner_api_key": OWNER_KEY,
}
ADMIN = 200
_MEMBER = 400
_GUEST = 600

#: The bot the stored state of a bridge on `CONFIG` is kept under.
CLAIM = f"Zulip bot {BOT_EMAIL} on {SERVER}"

# A link to an upload, as Zulip finds the ones a message attaches.
_UPLOAD_LINK = re.compile(r"\]\(/user_uploads/([^)\s]+)\)")

Handler = Callable[[httpx.Request], Awaitable[httpx.Response] | httpx.Response]


def listened_before() -> dict[str, object]:
    """The stored state of a bridge that has listened before, under `CONFIG`'s
    bot: its queue is long gone, so a start makes a new one and catches up
    as far back as a restart does."""
    return {"bot": CLAIM, "queue_id": "queue-gone", "last_event_id": 0}


def ok(**fields: Any) -> httpx.Response:
    return httpx.Response(200, json={"result": "success", "msg": "", **fields})


def error(code: str, msg: str, *, status: int = 400, **fields: Any) -> httpx.Response:
    return httpx.Response(
        status, json={"result": "error", "code": code, "msg": msg, **fields}
    )


def rate_limited(retry_after: float) -> httpx.Response:
    return httpx.Response(
        429,
        headers={"Retry-After": str(int(retry_after) + 1)},
        json={
            "result": "error",
            "code": "RATE_LIMIT_HIT",
            "msg": "API usage exceeded rate limit",
            "retry-after": retry_after,
        },
    )


def html(status: int) -> httpx.Response:
    return httpx.Response(status, text="<html>Bad gateway</html>")


def form(request: httpx.Request) -> dict[str, str]:
    if request.headers.get("content-type", "").startswith("multipart/"):
        return {}
    return {
        k: v[0]
        for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()
    }


@dataclass
class Queue:
    event_types: list[str]
    events: list[dict[str, Any]] = field(default_factory=list)
    next_id: int = 0
    alive: bool = True
    # The newest event let go of: a poll acknowledging less is refused, as
    # Zulip refuses it (`zerver/tornado/event_queue.py`).
    newest_pruned_id: int | None = None


@dataclass
class Failure:
    method: str
    path: str
    respond: Callable[[], httpx.Response]
    times: int
    when: Callable[[httpx.Request], bool]


class FakeZulip:
    """See the module docstring. `requests` records every call made."""

    def __init__(self) -> None:
        self.feature_level = 530
        self.version = "12.0"
        self.realm_url = SERVER
        self.realm: dict[str, Any] = {
            "allow_message_editing": True,
            "message_content_edit_limit_seconds": None,
            "topics_policy": "allow_empty_topic",
            "max_message_length": 10_000,
            "max_topic_length": 60,
            "require_unique_names": False,
        }
        self.users: dict[int, dict[str, Any]] = {}
        self.streams: dict[int, dict[str, Any]] = {}
        # The organization's default channels, which Zulip puts every new
        # member in, by id.
        self.default_streams: list[int] = []
        # Events that happen while a queue is registered: already in the
        # state the registration answers with, so it answers the last one's
        # id, and still in the queue until a poll acknowledges them.
        self.events_while_registering = 0
        self.messages: dict[int, dict[str, Any]] = {}
        self.unread: set[int] = set()
        self.reactions: dict[int, set[tuple[int, str]]] = {}
        self.queues: dict[str, Queue] = {}
        self.registrations: list[dict[str, str]] = []
        self.requests: list[httpx.Request] = []
        self.overrides: dict[tuple[str, str], Handler] = {}
        self.failures: list[Failure] = []
        self.uploads: dict[str, tuple[bytes, str]] = {}
        # Uploads Zulip won't attach to anyone's message, as for an upload
        # its sender can no longer open; and the messages it attached any to.
        self.withheld_uploads: set[str] = set()
        self.attached: set[int] = set()
        self.typing: list[dict[str, str]] = []
        # Each account's API key, by user id: a call signed with another is
        # refused, as is one from an account deactivated since.
        self.keys: dict[int, str] = {BOT_ID: API_KEY, OWNER_ID: OWNER_KEY}
        # How many pictures each bot was given, and who uploaded each file.
        self.avatars: dict[int, int] = {}
        self.upload_owners: dict[str, int] = {}
        # Whether a member may add others to a channel they are in, as
        # Zulip's default lets them.
        self.members_add_subscribers = True
        # Whether a member may make bots, as Zulip's default
        # `can_create_bots_group` lets them; admins always may here.
        self.members_make_bots = True
        # Direct messages to accounts other than the bot, unread, by account.
        self.dm_unread: dict[int, set[int]] = {}
        # An organization admin sees every channel, private ones it is not in
        # too; any other bot sees a private channel only while it is in it.
        self.bot_is_admin = False
        self.poll_wait = 0.01
        # Seconds the server's clock is ahead of this machine's.
        self.clock_offset = 0.0
        # Called once, after the next page of unread messages is read: for
        # something to happen while the bridge catches up.
        self.after_unread_page: Callable[[], None] | None = None
        # Zulip's rate limit on some accounts, by user id: at most so many
        # calls in any so many seconds (`limit`). Each of their calls is
        # answered with what is left, and one past it is refused and kept in
        # `refused_for_rate`.
        self.rate_limits: dict[int, tuple[int, float]] = {}
        self.refused_for_rate: list[httpx.Request] = []
        self._calls_by: dict[int, list[float]] = {}
        # How long deactivating a bot takes, as it takes Zulip seconds.
        self.deactivation_seconds = 0.0
        self.deactivating = 0
        self.most_deactivating = 0
        self._ids = itertools.count(100)
        self._stream_ids = itertools.count(1)
        self._submessage_ids = itertools.count(1)
        self._queue_ids = itertools.count(1)
        self._bot_ids = itertools.count(500)
        self.add_user(
            BOT_ID, BOT_NAME, email=BOT_EMAIL, is_bot=True, bot_type=1, owner=OWNER_ID
        )
        self.add_user(OWNER_ID, "Bot Owner", email=OWNER_EMAIL)
        self.users[NOTIFICATION_BOT_ID] = {
            "user_id": NOTIFICATION_BOT_ID,
            "full_name": "Notification Bot",
            "email": "notification-bot@zulip.example.com",
            "is_bot": True,
            "bot_type": 1,
            "is_active": True,
            "is_system_bot": True,
        }

    # ── Setting up ──────────────────────────────────────────────────────────

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every client the adapter makes talks to this fake, for one test."""
        for name, made in self._clients().items():
            monkeypatch.setattr(zulip_client, name, made)

    def patch(self) -> Callable[[], None]:
        """`install` without pytest's monkeypatch, for a state machine;
        returns what puts the real clients back."""
        before = {name: getattr(zulip_client, name) for name in self._clients()}
        for name, made in self._clients().items():
            setattr(zulip_client, name, made)

        def undo() -> None:
            for name, real in before.items():
                setattr(zulip_client, name, real)

        return undo

    def _clients(self) -> dict[str, Callable[..., httpx.AsyncClient]]:

        def api(
            config: ZulipConnectionConfig, policy: OutboundPolicy
        ) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url=config.server_url,
                auth=(config.bot_email, config.api_key),
                transport=httpx.MockTransport(self.handle),
            )

        def anonymous(server_url: str, policy: OutboundPolicy) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url=server_url, transport=httpx.MockTransport(self.handle)
            )

        def download(policy: OutboundPolicy) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.MockTransport(self.handle), follow_redirects=True
            )

        def account(
            server_url: str, email: str, api_key: str, policy: OutboundPolicy
        ) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url=server_url,
                auth=(email, api_key),
                transport=httpx.MockTransport(self.handle),
            )

        return {
            "api_client": api,
            "anonymous_client": anonymous,
            "download_client": download,
            "account_client": account,
        }

    def add_user(
        self,
        user_id: int,
        name: str,
        *,
        email: str | None = None,
        is_bot: bool = False,
        bot_type: int | None = None,
        owner: int | None = None,
    ) -> int:
        self.users[user_id] = {
            "user_id": user_id,
            "full_name": name,
            "email": email or f"user{user_id}@zulip.example.com",
            "is_bot": is_bot,
            "bot_type": bot_type,
            "bot_owner_id": owner,
            "is_active": True,
            "is_system_bot": False,
            "role": _MEMBER,
        }
        return user_id

    def add_stream(
        self,
        name: str,
        *,
        private: bool = False,
        members: tuple[int, ...] = (),
        bot_in: bool = True,
        topics_policy: str = "inherit",
        creator: int | None = None,
    ) -> int:
        stream_id = next(self._stream_ids)
        subscribers = set(members) | ({BOT_ID} if bot_in else set())
        self.streams[stream_id] = {
            "stream_id": stream_id,
            "name": name,
            "invite_only": private,
            "is_archived": False,
            "topics_policy": topics_policy,
            "creator_id": creator,
            "date_created": int(time.time() + self.clock_offset),
            "subscribers": subscribers,
        }
        return stream_id

    def on(self, method: str, path: str, handler: Handler) -> None:
        """Answer `method path` with `handler` instead of the fake's own."""
        self.overrides[(method, path)] = handler

    def fail(
        self,
        method: str,
        path: str,
        respond: Callable[[], httpx.Response],
        *,
        times: int = 1,
        when: Callable[[httpx.Request], bool] = lambda request: True,
    ) -> None:
        """Answer the next `times` calls to `method` on a path starting with
        `path`, and for which `when` holds, with `respond()` (which may raise,
        as a dropped connection does)."""
        self.failures.append(Failure(method, path, respond, times, when))

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def agent_bots(self) -> dict[str, dict[str, Any]]:
        """The bots the agent bots owner made, active or not, by email."""
        return {
            u["email"]: u
            for u in self.users.values()
            if u.get("bot_owner_id") == OWNER_ID and u["user_id"] != BOT_ID
        }

    def agent_bot(self, name: str) -> dict[str, Any]:
        """The owner's bot named `name`."""
        return next(u for u in self.agent_bots().values() if u["full_name"] == name)

    def caller_of(self, request: httpx.Request) -> int | None:
        """The account a request is signed by, or None for one signed by no
        account this fake keeps a key for."""
        header = request.headers.get("authorization", "")
        if not header.startswith("Basic "):
            return None
        email = base64.b64decode(header[6:]).decode().split(":", 1)[0]
        return next(
            (
                uid
                for uid, user in self.users.items()
                if user["email"].lower() == email.lower() and uid in self.keys
            ),
            None,
        )

    def posted(self) -> list[dict[str, str]]:
        """The forms of every message the bot posted, in order."""
        return [form(r) for r in self.sent("POST", "/api/v1/messages")]

    # ── People acting ───────────────────────────────────────────────────────

    def next_message_id(self, message_id: int) -> None:
        """Number the next message `message_id`, and those after it on from
        there."""
        self._ids = itertools.count(message_id)

    def post(
        self,
        sender: int,
        stream_id: int,
        topic: str,
        content: str,
        *,
        age_seconds: float = 0.0,
    ) -> int:
        """A message in a channel; the bot hears it where it is in the channel
        or is mentioned, as one unread unless it sent it."""
        stream = self.streams[stream_id]
        message = self._message(
            sender,
            content,
            age_seconds,
            type="stream",
            stream_id=stream_id,
            subject=topic,
            display_recipient=stream["name"],
        )
        mentioned = self._mentions_bot(content)
        if sender != BOT_ID and (BOT_ID in stream["subscribers"] or mentioned):
            self.unread.add(message["id"])
            self._deliver_message(message, mentioned)
        elif sender == BOT_ID:
            self._deliver_message(message, False)
        return int(message["id"])

    def dm(self, sender: int, content: str, *, others: tuple[int, ...] = ()) -> int:
        """A direct message to the bot from `sender`, with `others` too."""
        return self._direct(sender, sorted({sender, BOT_ID, *others}), content)

    def dm_to(self, sender: int, people: tuple[int, ...], content: str) -> int:
        """A direct message from `sender` to `people`, the bot among them or
        not."""
        return self._direct(sender, sorted({sender, *people}), content)

    def _direct(self, sender: int, people: list[int], content: str) -> int:
        message = self._message(
            sender,
            content,
            0.0,
            type="private",
            display_recipient=[
                {
                    "id": uid,
                    "email": self.users[uid]["email"],
                    "full_name": self.users[uid]["full_name"],
                }
                for uid in people
            ],
            subject="",
        )
        for uid in people:
            if uid not in (sender, BOT_ID):
                self.dm_unread.setdefault(uid, set()).add(message["id"])
        if BOT_ID not in people:
            return int(message["id"])
        if sender != BOT_ID:
            self.unread.add(message["id"])
        self._deliver_message(message, False)
        return int(message["id"])

    def vote(self, voter: int, poll_id: int, index: int, *, vote: int = 1) -> int:
        return self._submessage(
            voter,
            poll_id,
            {"type": "vote", "key": f"canned,{index}", "vote": vote},
        )

    def add_option(self, user: int, poll_id: int, option: str) -> int:
        return self._submessage(
            user, poll_id, {"type": "new_option", "idx": 1, "option": option}
        )

    def edit(self, editor: int, message_id: int, content: str) -> None:
        message = self.messages[message_id]
        message["content"] = content
        self._emit(
            "update_message",
            {
                "user_id": editor,
                "message_id": message_id,
                "message_ids": [message_id],
                "rendering_only": False,
                "content": content,
                **(
                    {"stream_id": message["stream_id"]}
                    if message["type"] == "stream"
                    else {}
                ),
                "flags": [],
            },
        )

    def rerender(self, message_id: int) -> None:
        self._emit(
            "update_message",
            {
                "user_id": None,
                "message_id": message_id,
                "message_ids": [message_id],
                "rendering_only": True,
                "content": self.messages[message_id]["content"],
                "flags": [],
            },
        )

    def move_topic(self, stream_id: int, old: str, new: str) -> None:
        moved = [
            m["id"]
            for m in self.messages.values()
            if m.get("stream_id") == stream_id and m["subject"].lower() == old.lower()
        ]
        for message_id in moved:
            self.messages[message_id]["subject"] = new
        if moved:
            self._emit(
                "update_message",
                {
                    "user_id": OWNER_ID,
                    "message_id": moved[0],
                    "message_ids": moved,
                    "rendering_only": False,
                    "stream_id": stream_id,
                    "orig_subject": old,
                    "subject": new,
                    "propagate_mode": "change_all",
                    "flags": [],
                },
            )

    def move_topic_to_channel(self, stream_id: int, topic: str, to_stream: int) -> None:
        """Move a whole topic, under its name, into another channel."""
        moved = [
            m["id"]
            for m in self.messages.values()
            if m.get("stream_id") == stream_id and m["subject"].lower() == topic.lower()
        ]
        for message_id in moved:
            self.messages[message_id]["stream_id"] = to_stream
            self.messages[message_id]["display_recipient"] = self.streams[to_stream][
                "name"
            ]
        if moved:
            self._emit(
                "update_message",
                {
                    "user_id": OWNER_ID,
                    "message_id": moved[0],
                    "message_ids": moved,
                    "rendering_only": False,
                    "stream_id": stream_id,
                    "new_stream_id": to_stream,
                    "orig_subject": topic,
                    "propagate_mode": "change_all",
                    "flags": [],
                },
            )

    def delete(self, message_id: int) -> None:
        message = self.messages.pop(message_id)
        self.unread.discard(message_id)
        extra: dict[str, Any] = (
            {
                "message_type": "stream",
                "stream_id": message["stream_id"],
                "topic": message["subject"],
            }
            if message["type"] == "stream"
            else {"message_type": "private"}
        )
        self._emit("delete_message", {"message_ids": [message_id], **extra})

    def react(
        self, user: int, message_id: int, emoji: str, *, add: bool = True
    ) -> None:
        self._emit(
            "reaction",
            {
                "op": "add" if add else "remove",
                "user_id": user,
                "message_id": message_id,
                "emoji_name": emoji,
                "emoji_code": "1f44d",
                "reaction_type": "unicode_emoji",
            },
        )

    def subscribe(self, user: int, stream_id: int) -> None:
        stream = self.streams[stream_id]
        stream["subscribers"].add(user)
        if user == BOT_ID:
            self._emit(
                "subscription",
                {"op": "add", "subscriptions": [self._subscription(stream_id)]},
            )
        else:
            self._emit(
                "subscription",
                {"op": "peer_add", "stream_ids": [stream_id], "user_ids": [user]},
            )

    def unsubscribe(self, user: int, stream_id: int) -> None:
        stream = self.streams[stream_id]
        stream["subscribers"].discard(user)
        if user == BOT_ID:
            self._emit(
                "subscription",
                {
                    "op": "remove",
                    "subscriptions": [{"stream_id": stream_id, "name": stream["name"]}],
                },
            )
        else:
            self._emit(
                "subscription",
                {"op": "peer_remove", "stream_ids": [stream_id], "user_ids": [user]},
            )

    def archive(self, stream_id: int) -> None:
        self.streams[stream_id]["is_archived"] = True
        self._emit(
            "stream",
            {
                "op": "update",
                "stream_id": stream_id,
                "name": self.streams[stream_id]["name"],
                "property": "is_archived",
                "value": True,
            },
        )

    def rename(self, stream_id: int, new: str) -> None:
        old = self.streams[stream_id]["name"]
        self.streams[stream_id]["name"] = new
        self._emit(
            "stream",
            {
                "op": "update",
                "stream_id": stream_id,
                "name": old,
                "property": "name",
                "value": new,
            },
        )

    def rename_user(self, user_id: int, name: str) -> None:
        self.users[user_id]["full_name"] = name
        self._emit(
            "realm_user",
            {"op": "update", "person": {"user_id": user_id, "full_name": name}},
        )

    def make_private(self, stream_id: int) -> None:
        self.streams[stream_id]["invite_only"] = True
        self._emit(
            "stream",
            {
                "op": "update",
                "stream_id": stream_id,
                "name": self.streams[stream_id]["name"],
                "property": "invite_only",
                "value": True,
            },
        )

    def set_realm(self, **changes: Any) -> None:
        self.realm.update(changes)
        self._emit(
            "realm",
            {"op": "update_dict", "property": "default", "data": dict(changes)},
        )

    def open_queue(self) -> str:
        """A queue registered for every event the adapter asks for, as one a
        bridge registered before it stopped; its id."""
        queue_id = f"queue-{next(self._queue_ids)}"
        self.queues[queue_id] = Queue(event_types=list(EVENT_TYPES))
        return queue_id

    def expire_queues(self) -> None:
        for queue in self.queues.values():
            queue.alive = False

    # ── Zulip's side ────────────────────────────────────────────────────────

    def _message(
        self, sender: int, content: str, age_seconds: float, **fields: Any
    ) -> dict[str, Any]:
        message_id = next(self._ids)
        message = {
            "id": message_id,
            "sender_id": sender,
            "sender_full_name": self.users[sender]["full_name"],
            "sender_email": self.users[sender]["email"],
            "content": content,
            "timestamp": int(time.time() - age_seconds),
            "submessages": [],
            **fields,
        }
        self.messages[message_id] = message
        if any(
            path in self.uploads
            and path not in self.withheld_uploads
            and self.upload_owners.get(path, sender) == sender
            for path in _UPLOAD_LINK.findall(content)
        ):
            self.attached.add(message_id)
        if content.startswith("/poll"):
            self._add_submessage(
                sender,
                message_id,
                {"widget_type": "poll", "extra_data": {}},
                emit=False,
            )
        return message

    def _mentions_bot(self, content: str) -> bool:
        name = self.users[BOT_ID]["full_name"]
        return f"@**{name}**" in content or f"@**{name}|{BOT_ID}**" in content

    def _deliver_message(self, message: dict[str, Any], mentioned: bool) -> None:
        flags = ["mentioned"] if mentioned else []
        if message["id"] not in self.unread:
            flags.append("read")
        self._emit("message", {"message": self._shown(message), "flags": flags})

    def _shown(self, message: dict[str, Any]) -> dict[str, Any]:
        shown = {k: v for k, v in message.items() if k != "submessages"}
        flags = [] if message["id"] in self.unread else ["read"]
        if self._mentions_bot(str(message["content"])):
            flags.append("mentioned")
        shown["flags"] = flags
        return shown

    def _bot_sees(self, stream: dict[str, Any]) -> bool:
        """Whether Zulip shows the bot this channel at all
        (`check_basic_stream_access`): it answers one it doesn't as it
        answers one that isn't there."""
        return (
            not stream["invite_only"]
            or BOT_ID in stream["subscribers"]
            or self.bot_is_admin
        )

    def _fetched(
        self, message: dict[str, Any], params: dict[str, str]
    ) -> dict[str, Any]:
        """A message as a fetch returns it: general chat under the name Zulip
        shows it by, unless the fetch says it takes the empty topic
        (`zerver/lib/message_cache.py`). Events always carry the empty topic,
        since the register asks for that."""
        shown = self._shown(message)
        if (
            shown["type"] == "stream"
            and shown["subject"] == ""
            and params.get("allow_empty_topic_name") != "true"
        ):
            shown["subject"] = "general chat"
        return shown

    def _subscription(self, stream_id: int) -> dict[str, Any]:
        stream = self.streams[stream_id]
        return {
            "stream_id": stream_id,
            "name": stream["name"],
            "invite_only": stream["invite_only"],
            "is_archived": stream["is_archived"],
            "creator_id": stream["creator_id"],
            "date_created": stream["date_created"],
        }

    def _submessage(self, sender: int, message_id: int, content: dict[str, Any]) -> int:
        return self._add_submessage(sender, message_id, content, emit=True)

    def _add_submessage(
        self, sender: int, message_id: int, content: dict[str, Any], *, emit: bool
    ) -> int:
        submessage_id = next(self._submessage_ids)
        sub = {
            "id": submessage_id,
            "message_id": message_id,
            "sender_id": sender,
            "msg_type": "widget",
            "content": json.dumps(content),
        }
        self.messages[message_id]["submessages"].append(sub)
        if emit:
            self._emit(
                "submessage",
                {
                    "submessage_id": submessage_id,
                    "message_id": message_id,
                    "sender_id": sender,
                    "msg_type": "widget",
                    "content": sub["content"],
                },
            )
        return submessage_id

    def _emit(self, kind: str, fields: dict[str, Any]) -> None:
        for queue in self.queues.values():
            if queue.alive and kind in queue.event_types:
                queue.events.append({"type": kind, "id": queue.next_id, **fields})
                queue.next_id += 1

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for failure in list(self.failures):
            if (
                request.method == failure.method
                and path.startswith(failure.path)
                and failure.when(request)
            ):
                failure.times -= 1
                if failure.times <= 0:
                    self.failures.remove(failure)
                return failure.respond()
        override = self.overrides.get((request.method, path))
        if override is not None:
            answer = override(request)
            return await answer if not isinstance(answer, httpx.Response) else answer
        caller = self.caller_of(request)
        if caller is not None:
            header = request.headers["authorization"]
            key = base64.b64decode(header[6:]).decode().split(":", 1)[1]
            if key != self.keys[caller]:
                return error("INVALID_API_KEY", "Invalid API key", status=401)
            if not self.users[caller]["is_active"]:
                return error("USER_DEACTIVATED", "Account is deactivated", status=401)
            if caller in self.rate_limits:
                return await self._rate_limited(request, caller)
        return await self._route(request)

    def limit(self, user_id: int, calls: int, seconds: float) -> None:
        """Hold the account `user_id` to `calls` calls in any `seconds`."""
        self.rate_limits[user_id] = (calls, seconds)

    async def _rate_limited(
        self, request: httpx.Request, caller: int
    ) -> httpx.Response:
        """Zulip's answer under its rate limit, as its `RateLimitMiddleware`
        gives it: what is left of the allowance and when it is whole again
        (once the newest call counted is out of the window) on every answer,
        and a call past it refused, until the oldest is out."""
        calls, seconds = self.rate_limits[caller]
        now = time.time()
        recent = [t for t in self._calls_by.get(caller, []) if t > now - seconds]
        if len(recent) >= calls:
            self._calls_by[caller] = recent
            self.refused_for_rate.append(request)
            refused = rate_limited(recent[0] + seconds - now)
            refused.headers.update(
                {
                    "X-RateLimit-Limit": str(calls),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(recent[-1] + seconds),
                }
            )
            return refused
        recent.append(now)
        self._calls_by[caller] = recent
        answer = await self._route(request)
        answer.headers.update(
            {
                "X-RateLimit-Limit": str(calls),
                "X-RateLimit-Remaining": str(calls - len(recent)),
                "X-RateLimit-Reset": str(recent[-1] + seconds),
            }
        )
        return answer

    async def _route(self, request: httpx.Request) -> httpx.Response:
        """Zulip's answer, as the account that signed `request` (the bot where
        none this fake keeps a key for did)."""
        signed = self.caller_of(request)
        caller = BOT_ID if signed is None else signed
        method = request.method
        parts = request.url.path.strip("/").split("/")
        if parts[:1] == ["user_uploads"]:
            stored = self.uploads.get("/".join(parts[2:]))
            if parts[1:2] != ["temporary"] or stored is None:
                return httpx.Response(404)
            return httpx.Response(
                200, content=stored[0], headers={"content-type": stored[1]}
            )
        if parts[:2] != ["api", "v1"]:
            return httpx.Response(404, text="not found")
        rest = parts[2:]
        params = dict(request.url.params)
        data = form(request)
        match (method, rest):
            case ("GET", ["server_settings"]):
                return ok(
                    zulip_version=self.version,
                    zulip_feature_level=self.feature_level,
                    realm_url=self.realm_url,
                    realm_name="Example Org",
                )
            case ("GET", ["users", "me"]):
                me = self.users[caller]
                return ok(**me, is_admin=me.get("role", _MEMBER) <= ADMIN)
            case ("GET", ["users", "me", "subscriptions"]):
                # Unlike a register, this leaves archived channels out.
                return ok(
                    subscriptions=[
                        self._subscription(sid)
                        for sid, s in self.streams.items()
                        if BOT_ID in s["subscribers"] and not s["is_archived"]
                    ]
                )
            case ("POST", ["users", "me", "subscriptions"]):
                return self._subscribe(data, caller)
            case ("DELETE", ["users", "me", "subscriptions"]):
                for name in json.loads(params["subscriptions"]):
                    for sid, stream in self.streams.items():
                        if stream["name"] == name and BOT_ID in stream["subscribers"]:
                            self.unsubscribe(BOT_ID, sid)
                return ok(removed=[], not_removed=[])
            case ("GET", ["users"]):
                return ok(
                    members=[
                        u for u in self.users.values() if not u.get("is_system_bot")
                    ]
                )
            case ("POST", ["users", user_id, "reactivate"]):
                return self._reactivate(int(user_id), caller)
            case ("GET", ["bots"]):
                return ok(
                    bots=[
                        {
                            "username": u["email"],
                            "full_name": u["full_name"],
                            "api_key": self.keys[u["user_id"]],
                        }
                        for u in self.users.values()
                        if u.get("bot_owner_id") == caller and u["is_active"]
                    ]
                )
            case ("POST", ["bots"]):
                return self._make_bot(request, data, caller)
            case ("PATCH", ["bots", bot_id]):
                return self._change_bot(request, int(bot_id), data, caller)
            case ("DELETE", ["bots", bot_id]):
                refused = self._not_owner(int(bot_id), caller)
                if refused is not None:
                    return refused
                self.deactivating += 1
                self.most_deactivating = max(self.most_deactivating, self.deactivating)
                try:
                    await asyncio.sleep(self.deactivation_seconds)
                finally:
                    self.deactivating -= 1
                self.users[int(bot_id)]["is_active"] = False
                return ok()
            case ("GET", ["bots", bot_id, "api_key"]):
                refused = self._not_owner(int(bot_id), caller)
                if refused is not None:
                    return refused
                return ok(api_key=self.keys[int(bot_id)])
            case ("GET", ["users", user_id]):
                # Zulip's own bots live in a realm of their own, which this
                # endpoint doesn't look in.
                found = self.users.get(int(user_id))
                if found is None or found.get("is_system_bot"):
                    return error("BAD_REQUEST", "No such user")
                return ok(user=found)
            case ("GET", ["users", user_id, "subscriptions", stream_id]):
                checked = self.streams.get(int(stream_id))
                if checked is None or not self._bot_sees(checked):
                    return error("BAD_REQUEST", "Invalid channel ID")
                return ok(is_subscribed=int(user_id) in checked["subscribers"])
            case ("POST", ["register"]):
                return self._register(data)
            case ("GET", ["events"]):
                return await self._events(params)
            case ("DELETE", ["events"]):
                self.queues.pop(params["queue_id"], None)
                return ok()
            case ("GET", ["messages"]) if caller != BOT_ID:
                narrow = json.loads(params.get("narrow", "[]"))
                assert narrow == [
                    {"operator": "is", "operand": "dm"},
                    {"operator": "is", "operand": "unread"},
                ], narrow
                unread = self.dm_unread.get(caller, set())
                return ok(
                    messages=[
                        self._shown(self.messages[i])
                        for i in sorted(unread)
                        if i in self.messages
                    ],
                    found_newest=True,
                    found_oldest=True,
                    found_anchor=True,
                )
            case ("GET", ["messages"]):
                return self._messages(params)
            case ("POST", ["messages"]):
                return self._send(data, caller)
            case ("POST", ["messages", "flags"]):
                ids = json.loads(data["messages"])
                if data.get("op") == "add" and data.get("flag") == "read":
                    if caller == BOT_ID:
                        self.unread.difference_update(ids)
                    else:
                        self.dm_unread.get(caller, set()).difference_update(ids)
                return ok(messages=ids)
            case ("POST", ["messages", "flags", "narrow"]):
                narrow = json.loads(data["narrow"])
                matched = [m["id"] for m in self._visible(narrow)]
                self.unread.difference_update(matched)
                return ok(
                    processed_count=len(matched),
                    updated_count=len(matched),
                    found_newest=True,
                    found_oldest=True,
                )
            case ("GET", ["messages", message_id]):
                found = self.messages.get(int(message_id))
                if found is None:
                    return error("BAD_REQUEST", "Invalid message(s)")
                return ok(
                    message={
                        **self._fetched(found, params),
                        "submessages": found["submessages"],
                    }
                )
            case ("PATCH", ["messages", message_id]):
                return self._edit(int(message_id), data, caller)
            case ("DELETE", ["messages", message_id]):
                if int(message_id) not in self.messages:
                    return error("BAD_REQUEST", "Invalid message(s)")
                if self.messages[int(message_id)]["sender_id"] != caller:
                    return error(
                        "BAD_REQUEST",
                        "You don't have permission to delete this message",
                    )
                self.delete(int(message_id))
                return ok()
            case ("POST", ["messages", message_id, "reactions"]):
                return self._react(
                    int(message_id), data["emoji_name"], add=True, by=caller
                )
            case ("DELETE", ["messages", message_id, "reactions"]):
                return self._react(
                    int(message_id), params["emoji_name"], add=False, by=caller
                )
            case ("POST", ["submessage"]):
                return self._post_submessage(data, caller)
            case ("POST", ["typing"]):
                self.typing.append(data)
                return ok()
            case ("GET", ["get_stream_id"]):
                for sid, stream in self.streams.items():
                    if (
                        stream["name"].lower() == params["stream"].lower()
                        and not stream["is_archived"]
                    ):
                        return ok(stream_id=sid)
                return error(
                    "BAD_REQUEST", f"Invalid channel name '{params['stream']}'"
                )
            case ("GET", ["streams"]):
                archived = not json.loads(params.get("exclude_archived", "true"))
                return ok(
                    streams=[
                        {k: v for k, v in s.items() if k != "subscribers"}
                        for s in self.streams.values()
                        if (not s["invite_only"] or BOT_ID in s["subscribers"])
                        and (archived or not s["is_archived"])
                    ]
                )
            case ("GET", ["streams", stream_id]):
                shown = self.streams.get(int(stream_id))
                if shown is None or not self._bot_sees(shown):
                    return error("BAD_REQUEST", "Invalid channel ID")
                return ok(stream={k: v for k, v in shown.items() if k != "subscribers"})
            case ("GET", ["streams", stream_id, "members"]):
                listed = self._described(int(stream_id))
                if listed is None:
                    return error("BAD_REQUEST", "Invalid channel ID")
                return ok(subscribers=sorted(listed["subscribers"]))
            case ("POST", ["user_uploads"]):
                name = "file.bin"
                body = request.content
                if b'filename="' in body:
                    name = body.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
                path = f"{1 if caller == BOT_ID else caller}/ab/{name}"
                self.uploads[path] = (b"uploaded", "application/octet-stream")
                self.upload_owners[path] = caller
                return ok(url=f"/user_uploads/{path}", uri=f"/user_uploads/{path}")
            case ("GET", ["user_uploads", *upload]):
                path = "/".join(upload)
                if path not in self.uploads:
                    return error("BAD_REQUEST", "Invalid upload")
                return ok(url=f"/user_uploads/temporary/{path}")
        return error("BAD_REQUEST", f"The fake has no {method} {request.url.path}")

    def _register(self, data: dict[str, str]) -> httpx.Response:
        self.registrations.append(data)
        capabilities = json.loads(data.get("client_capabilities", "{}"))
        if not capabilities.get("notification_settings_null"):
            return error("BAD_REQUEST", "notification_settings_null is required")
        queue_id = f"queue-{next(self._queue_ids)}"
        queue = Queue(event_types=json.loads(data["event_types"]))
        for _ in range(self.events_while_registering):
            queue.events.append({"type": "heartbeat", "id": queue.next_id})
            queue.next_id += 1
        self.queues[queue_id] = queue
        fetched = json.loads(data.get("fetch_event_types", data["event_types"]))
        answer: dict[str, Any] = {
            "queue_id": queue_id,
            "last_event_id": queue.next_id - 1,
            "zulip_feature_level": self.feature_level,
        }
        if self.feature_level >= 481:
            answer["idle_queue_timeout_secs"] = int(data.get("idle_queue_timeout", 600))
        if "realm" in fetched:
            answer.update(
                realm_allow_message_editing=self.realm["allow_message_editing"],
                realm_message_content_edit_limit_seconds=self.realm[
                    "message_content_edit_limit_seconds"
                ],
                realm_topics_policy=self.realm["topics_policy"],
                realm_require_unique_names=self.realm["require_unique_names"],
                max_message_length=self.realm["max_message_length"],
                max_topic_length=self.realm["max_topic_length"],
            )
        if "realm_user" in fetched:
            answer["realm_users"] = [
                u for u in self.users.values() if not u.get("is_system_bot")
            ]
            answer["cross_realm_bots"] = [
                u for u in self.users.values() if u.get("is_system_bot")
            ]
        if "subscription" in fetched:
            answer["subscriptions"] = [
                self._subscription(sid)
                for sid, s in self.streams.items()
                if BOT_ID in s["subscribers"]
            ]
        if "message" in fetched:
            answer["max_message_id"] = max(self.messages, default=-1)
        if "default_streams" in fetched:
            answer["realm_default_streams"] = list(self.default_streams)
        return ok(**answer)

    async def _events(self, params: dict[str, str]) -> httpx.Response:
        queue = self.queues.get(params["queue_id"])
        if queue is None or not queue.alive:
            return error(
                "BAD_EVENT_QUEUE_ID", f"Bad event queue ID: {params['queue_id']}"
            )
        last = int(params["last_event_id"])
        if queue.newest_pruned_id is not None and last < queue.newest_pruned_id:
            return error(
                "BAD_REQUEST", f"An event newer than {last} has already been pruned!"
            )
        for event in queue.events:
            if event["id"] <= last:
                queue.newest_pruned_id = event["id"]
        queue.events = [e for e in queue.events if e["id"] > last]
        if not queue.events:
            await asyncio.sleep(self.poll_wait)
            if not queue.alive:
                return error(
                    "BAD_EVENT_QUEUE_ID", f"Bad event queue ID: {params['queue_id']}"
                )
        if not queue.events:
            queue.events.append({"type": "heartbeat", "id": queue.next_id})
            queue.next_id += 1
        return ok(events=list(queue.events), queue_id=params["queue_id"])

    def _visible(self, narrow: list[dict[str, Any]]) -> list[dict[str, Any]]:
        found = []
        for message in sorted(self.messages.values(), key=lambda m: m["id"]):
            if not self._readable(message):
                continue
            if all(self._matches(message, term) for term in narrow):
                found.append(message)
        return found

    def _readable(self, message: dict[str, Any]) -> bool:
        """Whether the bot may read a message: a private channel's when it is
        in the channel, or the message mentions it, which hands it a copy."""
        if message["type"] == "private":
            return any(r["id"] == BOT_ID for r in message["display_recipient"])
        stream = self.streams.get(message["stream_id"])
        return stream is not None and (
            not stream["invite_only"]
            or BOT_ID in stream["subscribers"]
            or self._mentions_bot(str(message["content"]))
        )

    def _described(self, stream_id: int) -> dict[str, Any] | None:
        """A channel as Zulip describes it to the bot: not a private one the
        bot isn't in, which Zulip answers as if there were no such channel."""
        stream = self.streams.get(stream_id)
        if stream is None or not self._bot_sees(stream):
            return None
        return stream

    def _matches(self, message: dict[str, Any], term: dict[str, Any]) -> bool:
        operator, operand = term["operator"], term["operand"]
        if operator == "is" and operand == "unread":
            return message["id"] in self.unread
        if operator in ("channel", "stream"):
            return message.get("stream_id") == int(operand)
        if operator == "id":
            return message["id"] == int(operand)
        if operator == "has" and operand == "attachment":
            return message["id"] in self.attached
        if operator == "topic":
            return (
                message["type"] == "stream"
                and message["subject"].lower() == str(operand).lower()
            )
        raise AssertionError(f"The fake has no narrow {term}")

    def _messages(self, params: dict[str, str]) -> httpx.Response:
        if "message_ids" in params:
            # Those asked for that the bot has a copy of, with their votes.
            # Zulip keeps the sender's copy, so the bot's own messages are
            # given back even in a private channel it has since left; one
            # that is gone is left out.
            wanted = set(json.loads(params["message_ids"]))
            return ok(
                messages=[
                    {**self._shown(m), "submessages": m["submessages"]}
                    for m in sorted(self.messages.values(), key=lambda m: m["id"])
                    if m["id"] in wanted
                    and (m["sender_id"] == BOT_ID or self._readable(m))
                ],
                found_anchor=False,
                found_oldest=False,
                found_newest=False,
            )
        answer = self._page(params)
        hook = self.after_unread_page
        if hook is not None and "unread" in params.get("narrow", ""):
            self.after_unread_page = None
            hook()
        return answer

    def _page(self, params: dict[str, str]) -> httpx.Response:
        found = self._visible(json.loads(params.get("narrow", "[]")))
        anchor = params["anchor"]
        before = int(params.get("num_before", "0"))
        after = int(params.get("num_after", "0"))
        include = json.loads(params.get("include_anchor", "true"))
        if anchor == "oldest":
            picked = found[: after + 1]
        elif anchor == "newest":
            picked = found[max(0, len(found) - before - 1) :]
        else:
            pivot = int(anchor)
            older = [m for m in found if m["id"] < pivot][-before:] if before else []
            at = [m for m in found if m["id"] == pivot] if include else []
            newer = [m for m in found if m["id"] > pivot][:after]
            picked = older + at + newer
        return ok(
            messages=[self._fetched(m, params) for m in picked],
            found_newest=not found or (picked and picked[-1]["id"] == found[-1]["id"]),
            found_oldest=True,
            found_anchor=True,
        )

    def _send(self, data: dict[str, str], sender: int) -> httpx.Response:
        content = data["content"]
        if len(content) > self.realm["max_message_length"]:
            return error("BAD_REQUEST", "Message too long")
        if data["type"] == "direct":
            to = json.loads(data["to"])
            for uid in to:
                user = self.users.get(int(uid))
                if user is None or not user["is_active"]:
                    return error("BAD_REQUEST", f"'{uid}' is no longer using Zulip.")
            message_id = self._direct(sender, sorted({sender, *map(int, to)}), content)
        else:
            stream = self.streams.get(int(data["to"]))
            if stream is None or (
                stream["invite_only"] and sender not in stream["subscribers"]
            ):
                return error(
                    "STREAM_DOES_NOT_EXIST",
                    f"Channel with ID '{data['to']}' does not exist",
                )
            if stream["is_archived"]:
                return error(
                    "BAD_REQUEST",
                    f"Not authorized to send to channel '{stream['name']}'",
                )
            topic = data.get("topic", "")
            policy = stream["topics_policy"]
            if policy == "inherit":
                policy = self.realm["topics_policy"]
            if topic == "" and policy == "disable_empty_topic":
                return error(
                    "BAD_REQUEST",
                    "Sending messages to the general chat is not allowed in this channel.",
                )
            if topic != "" and policy == "empty_topic_only":
                return error(
                    "BAD_REQUEST",
                    "Only the general chat topic is allowed in this channel.",
                )
            message_id = self.post(sender, int(data["to"]), topic, content)
        if sender == BOT_ID and data.get("read_by_sender") != "true":
            self.unread.add(message_id)
        return ok(id=message_id)

    def _edit(
        self, message_id: int, data: dict[str, str], editor: int
    ) -> httpx.Response:
        message = self.messages.get(message_id)
        if message is None:
            return error("BAD_REQUEST", "Invalid message(s)")
        if message["sender_id"] != editor:
            return error(
                "BAD_REQUEST", "You don't have permission to edit this message"
            )
        if message["content"].startswith("/poll"):
            return error("BAD_REQUEST", "Widgets cannot be edited.")
        if not self.realm["allow_message_editing"]:
            return error(
                "BAD_REQUEST", "Your organization has turned off message editing"
            )
        limit = self.realm["message_content_edit_limit_seconds"]
        if limit is not None and time.time() - message["timestamp"] > limit + 20:
            return error(
                "BAD_REQUEST", "The time limit for editing this message has passed"
            )
        if len(data["content"]) > self.realm["max_message_length"]:
            return error("BAD_REQUEST", "Message too long")
        self.edit(editor, message_id, data["content"])
        return ok()

    def _react(
        self, message_id: int, emoji: str, *, add: bool, by: int
    ) -> httpx.Response:
        if message_id not in self.messages:
            return error("BAD_REQUEST", "Invalid message(s)")
        marks = self.reactions.setdefault(message_id, set())
        if add and (by, emoji) in marks:
            return error("REACTION_ALREADY_EXISTS", "Reaction already exists.")
        if not add and (by, emoji) not in marks:
            return error("REACTION_DOES_NOT_EXIST", "Reaction doesn't exist.")
        if add:
            marks.add((by, emoji))
        else:
            marks.discard((by, emoji))
        self.react(by, message_id, emoji, add=add)
        return ok()

    def _post_submessage(self, data: dict[str, str], sender: int) -> httpx.Response:
        message_id = int(data["message_id"])
        message = self.messages.get(message_id)
        if message is None:
            return error("BAD_REQUEST", "Invalid message(s)")
        content = json.loads(data["content"])
        if content.get("type") == "question" and message["sender_id"] != sender:
            return error("BAD_REQUEST", "You can't edit this poll's question.")
        self._submessage(sender, message_id, content)
        return ok()

    # ── Bots made by a person ───────────────────────────────────────────────

    def _name_refused(
        self, name: str, *, but: int | None, unique: bool = True
    ) -> str | None:
        """Why Zulip refuses `name` for an account other than `but`, as it
        does: held exactly by another active account
        (`check_bot_name_available`), or, where the organization requires
        unique names and `unique` (a reactivation isn't checked for them), by
        any other account once NFKC-normalized and casefolded
        (`check_full_name`)."""
        if unique and self.realm["require_unique_names"]:
            folded = unicodedata.normalize("NFKC", name.strip()).casefold()
            if any(
                unicodedata.normalize("NFKC", u["full_name"]).casefold() == folded
                for uid, u in self.users.items()
                if uid != but
            ):
                return "Unique names required in this organization."
        if any(
            u["full_name"] == name.strip() and u["is_active"]
            for uid, u in self.users.items()
            if uid != but
        ):
            return "Name is already in use."
        return None

    def _make_bot(
        self, request: httpx.Request, data: dict[str, str], caller: int
    ) -> httpx.Response:
        maker = self.users[caller]
        if maker["is_bot"]:
            return error("BAD_REQUEST", "This endpoint does not accept bot requests.")
        if maker.get("role") == _GUEST:
            return error("BAD_REQUEST", "Not allowed for guest users")
        if request.headers.get("content-type", "").startswith("multipart/"):
            data = _multipart_fields(request)
        # In the order Zulip's `add_bot_backend` checks: the name against
        # every account where names must be unique, the address, the name
        # against active accounts, then whether the maker may make bots.
        name = data["full_name"]
        refused = self._name_refused(name, but=None)
        if refused == "Unique names required in this organization.":
            return error("BAD_REQUEST", refused)
        email = f"{data['short_name']}-bot@zulip.example.com"
        if any(u["email"] == email for u in self.users.values()):
            return error("BAD_REQUEST", "Email is already in use.")
        if refused is not None:
            return error("BAD_REQUEST", refused)
        if not self.members_make_bots and maker.get("role", _MEMBER) > ADMIN:
            return error("BAD_REQUEST", "Insufficient permission")
        user_id = next(self._bot_ids)
        self.add_user(
            user_id,
            name,
            email=email,
            is_bot=True,
            bot_type=int(data["bot_type"]),
            owner=caller,
        )
        self.keys[user_id] = f"placeholder-key-{user_id}"
        self._emit("realm_user", {"op": "add", "person": self.users[user_id]})
        return ok(user_id=user_id, api_key=self.keys[user_id], avatar_url="")

    def _not_owner(self, bot_id: int, caller: int) -> httpx.Response | None:
        bot = self.users.get(bot_id)
        if bot is None or not bot["is_bot"]:
            return error("BAD_REQUEST", "No such bot")
        # As Zulip's `access_bot_by_id`: a bot's owner, or an organization
        # administrator.
        if (
            bot.get("bot_owner_id") != caller
            and self.users[caller].get("role", _MEMBER) > ADMIN
        ):
            return error("BAD_REQUEST", "Insufficient permission")
        return None

    def _change_bot(
        self, request: httpx.Request, bot_id: int, data: dict[str, str], caller: int
    ) -> httpx.Response:
        refused = self._not_owner(bot_id, caller)
        if refused is not None:
            return refused
        if request.headers.get("content-type", "").startswith("multipart/"):
            self.avatars[bot_id] = self.avatars.get(bot_id, 0) + 1
            return ok()
        if "full_name" in data:
            refused = self._name_refused(data["full_name"], but=bot_id)
            if refused is not None:
                return error("BAD_REQUEST", refused)
            self.rename_user(bot_id, data["full_name"])
        if "bot_owner_id" in data:
            # As Zulip's `patch_bot_backend`: only an administrator gives a
            # bot to another owner, an active person.
            if self.users[caller].get("role", _MEMBER) > ADMIN:
                return error(
                    "UNAUTHORIZED_PRINCIPAL", "Must be an organization administrator"
                )
            owner = self.users.get(int(data["bot_owner_id"]))
            if owner is None or not owner["is_active"] or owner["is_bot"]:
                return error("BAD_REQUEST", "Failed to change owner")
            self.users[bot_id]["bot_owner_id"] = owner["user_id"]
        return ok()

    def _reactivate(self, user_id: int, caller: int) -> httpx.Response:
        refused = self._not_owner(user_id, caller)
        if refused is not None:
            return refused
        user = self.users[user_id]
        if self._name_refused(user["full_name"], but=user_id, unique=False):
            return error(
                "BAD_REQUEST",
                f'There is already an active bot named "{user["full_name"]}" in '
                "this organization. To reactivate this bot, you must rename or "
                "deactivate the other one first.",
            )
        user["is_active"] = True
        return ok()

    def _subscribe(self, data: dict[str, str], caller: int) -> httpx.Response:
        principals = [int(p) for p in json.loads(data.get("principals", f"[{caller}]"))]
        if principals != [caller] and not self.members_add_subscribers:
            return error("BAD_REQUEST", "Insufficient permission")
        for sub in json.loads(data["subscriptions"]):
            if len(sub["name"]) > 60:
                return error(
                    "BAD_REQUEST", "Channel name too long (limit: 60 characters)."
                )
            if len(sub.get("description", "")) > 1024:
                return error("BAD_REQUEST", "description is too long (limit: 1024)")
            found = [
                sid
                for sid, s in self.streams.items()
                if s["name"].lower() == sub["name"].lower()
            ]
            if found:
                stream_id = found[0]
            else:
                stream_id = self.add_stream(
                    sub["name"],
                    private=json.loads(data.get("invite_only", "false")),
                    bot_in=False,
                    creator=BOT_ID,
                )
            for principal in principals:
                if principal not in self.users:
                    return error("BAD_REQUEST", f"No such user {principal}")
                if principal not in self.streams[stream_id]["subscribers"]:
                    self.subscribe(principal, stream_id)
        return ok(subscribed={}, already_subscribed={})


def _multipart_fields(request: httpx.Request) -> dict[str, str]:
    """The plain fields of a multipart form, files left out."""
    fields: dict[str, str] = {}
    for part in request.content.split(b"--")[1:]:
        head, _, body = part.partition(b"\r\n\r\n")
        named = re.search(rb'name="([^"]+)"', head)
        if named and b"filename=" not in head:
            fields[named.group(1).decode()] = body.rstrip(b"\r\n").decode()
    return fields


# ── Driving an adapter against the fake ─────────────────────────────────────


@dataclass
class Heard:
    """Everything an adapter handed the bridge, and the bridge's side of the
    hold and the stored state."""

    messages: list[InboundMessage] = field(default_factory=list)
    commands: list[InboundCommand] = field(default_factory=list)
    user_joins: list[InboundUserJoin] = field(default_factory=list)
    agent_joins: list[InboundAgentJoin] = field(default_factory=list)
    app_joins: list[InboundAppJoin] = field(default_factory=list)
    leaves: list[InboundUserLeave] = field(default_factory=list)
    interactions: list[InboundInteraction] = field(default_factory=list)
    deleted: list[InboundMessageDeleted] = field(default_factory=list)
    edited: list[InboundMessageEdited] = field(default_factory=list)
    removed: list[InboundChannelRemoved] = field(default_factory=list)
    reactions: list[InboundReaction] = field(default_factory=list)
    renamed: list[tuple[str, str, str]] = field(default_factory=list)
    typed: list[tuple[str, str]] = field(default_factory=list)
    saved: list[dict[str, object]] = field(default_factory=list)
    holds: bool = True
    # A graceful hand-over: the hold is let go, but the bridge's lease is
    # still this process's, so a save still lands.
    handing_over: bool = False
    linked: set[str] = field(default_factory=set)

    @property
    def message_refs(self) -> list[str]:
        return [m.message_ref for m in self.messages]


def make_adapter(
    state: dict[str, object] | None,
    *,
    listening: bool,
    config: dict[str, object] = CONFIG,
) -> tuple[ZulipAdapter, Heard]:
    """A Zulip adapter wired as the lifecycle wires one, with its handlers
    recording into `Heard` and its timings shortened for tests."""
    heard = Heard()
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(config))
    every_sender_an_agent(adapter)
    adapter.set_outbound_policy(OutboundPolicy.parse(""))
    adapter.set_listening(listening)
    adapter.set_hold_check(lambda: heard.holds)
    adapter.set_adapter_state(state)

    async def persist(saved: dict[str, object]) -> None:
        if not (heard.holds or heard.handing_over):
            raise RuntimeError("this process no longer holds the bridge")
        heard.saved.append(saved)

    adapter.set_adapter_state_persister(persist)

    async def into(items: list[Any], item: Any) -> None:
        items.append(item)

    adapter.set_takeback_handlers(
        on_message_deleted=lambda item: into(heard.deleted, item),
        on_message_edited=lambda item: into(heard.edited, item),
        on_channel_removed=lambda item: into(heard.removed, item),
    )
    adapter.set_reaction_handler(lambda item: into(heard.reactions, item))
    adapter.set_interaction_handler(lambda item: into(heard.interactions, item))
    adapter.set_user_left_handler(lambda item: into(heard.leaves, item))

    async def renamed(channel_id: str, old: str, new: str) -> None:
        heard.renamed.append((channel_id, old, new))

    async def typed(channel_id: str, channel_type: str) -> None:
        heard.typed.append((channel_id, channel_type))

    async def linked(user_id: str) -> bool:
        return user_id in heard.linked

    adapter.set_channel_rename_handler(renamed)
    adapter.set_channel_type_handler(typed)
    adapter.set_linked_member_check(linked)
    adapter.retry_seconds = 0.01
    adapter.dead_bot_retry_seconds = 0.01
    adapter.version_recheck_seconds = 0.01
    adapter.position_save_seconds = 0.0
    adapter.relay_retry_seconds = 0.05
    adapter.catch_up_calls_per_minute = 60_000_000.0
    adapter.send_throttle_wait_seconds = 0.05
    return adapter, heard


async def start(adapter: ZulipAdapter, heard: Heard) -> None:
    async def into(items: list[Any], item: Any) -> None:
        items.append(item)

    await adapter.start(
        lambda item: into(heard.messages, item),
        lambda item: into(heard.commands, item),
        lambda item: into(heard.agent_joins, item),
        lambda item: into(heard.user_joins, item),
        lambda item: into(heard.app_joins, item),
    )


async def until(check: Callable[[], bool], *, seconds: float = 3.0) -> None:
    """Wait for `check` to hold, failing the test when it doesn't in time."""
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the adapter")
        await asyncio.sleep(0.005)
