"""Lark's Open API, as much of it as a Switch bridge uses.

Every call is made as the app itself, with a tenant access token the app's own
ID and secret buy. The token lasts two hours and is bought again before then;
one Lark says is no longer valid is dropped and bought again once, which is
what a token revoked by a rotated secret looks like from here.

Lark answers most refusals with HTTP 400 and says which in a numeric `code` in
the body. `LarkApiError` keeps both, and the properties on it are where the
codes this bridge acts on are named.

Lark and Feishu are one platform on two clouds: Lark at larksuite.com, for
organisations outside mainland China, and Feishu at feishu.cn. An app belongs to
one of them, and its ID and secret work only there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from email.message import Message
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

Cloud = Literal["lark", "feishu"]

#: Where each cloud's Open API is.
API_HOSTS: dict[Cloud, str] = {
    "lark": "https://open.larksuite.com",
    "feishu": "https://open.feishu.cn",
}

# Bought again this long before Lark says the token expires, so a call never
# goes out with one that lapses on the way.
_TOKEN_MARGIN = 300.0

# How long a throttled call is waited out in place before the throttle is
# handed to the caller. Lark names no wait, so this is a short pause for an
# ordinary burst rather than a schedule.
_THROTTLE_WAIT = 1.0

# Codes Lark answers with in the body. Named for what this bridge does about
# them; Lark's own explanation is kept in the error's message.
_TOKEN_INVALID = frozenset({99991661, 99991663, 99991668})
_THROTTLED = frozenset({99991400, 230020, 232019})
# The message, or the chat it was in, is no longer there.
_GONE = frozenset({230011, 230110, 231003, 231004, 232009})
_BOT_NOT_IN_CHAT = 230002
_EDIT_LIMIT_REACHED = 230072
_EDIT_WINDOW_PASSED = frozenset({230075, 230031})
_NO_SCOPE = 99991672


class LarkApiError(Exception):
    """Lark refused a request, or answered one in a way this cannot use.

    `status` is the HTTP status (0 for a refusal made here, before anything
    was sent) and `code` Lark's own error code, 0 when the body named none.
    The message leads with Lark's explanation, which is what an operator can
    act on.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: int = 0,
        log_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.log_id = log_id

    @property
    def unauthorized(self) -> bool:
        return self.status == 401 or self.code in _TOKEN_INVALID

    @property
    def throttled(self) -> bool:
        return self.status == 429 or self.code in _THROTTLED

    @property
    def gone(self) -> bool:
        return self.status == 404 or self.code in _GONE

    @property
    def not_in_chat(self) -> bool:
        return self.code == _BOT_NOT_IN_CHAT

    @property
    def out_of_edits(self) -> bool:
        """A message that has had all the edits Lark allows, or whose time
        for editing has passed."""
        return self.code == _EDIT_LIMIT_REACHED or self.code in _EDIT_WINDOW_PASSED

    @property
    def missing_scope(self) -> bool:
        return self.code == _NO_SCOPE


class LarkFileTooLarge(Exception):
    """A file is larger than this bridge will take in."""

    def __init__(self, filename: str, limit: int) -> None:
        super().__init__(
            f"{filename} is larger than the {limit // (1024 * 1024)} MB this "
            "bridge accepts"
        )
        self.filename = filename
        self.limit = limit


def _error(operation: str, response: httpx.Response) -> LarkApiError:
    """A `LarkApiError` leading with Lark's own explanation."""
    code = 0
    explanation = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        raw_code = body.get("code")
        code = raw_code if isinstance(raw_code, int) else 0
        explanation = str(body.get("msg") or "")
    if not explanation:
        explanation = response.reason_phrase or "no explanation given"
    log_id = response.headers.get("x-tt-logid")
    message = f"{operation}: Lark answered {response.status_code}"
    if code:
        message += f" (code {code})"
    message += f": {explanation}"
    if log_id:
        message += f" (log id {log_id})"
    return LarkApiError(message, status=response.status_code, code=code, log_id=log_id)


def _filename(response: httpx.Response, fallback: str) -> str:
    disposition = response.headers.get("content-disposition")
    if disposition:
        header = Message()
        header["content-disposition"] = disposition
        name = header.get_filename()
        if name:
            return name.replace("/", "_").replace("\\", "_").strip() or fallback
    return fallback


class LarkClient:
    """The app's Open API client. One per adapter; the http client is borrowed."""

    def __init__(
        self, app_id: str, app_secret: str, cloud: Cloud, http: httpx.AsyncClient
    ) -> None:
        self.app_id = app_id
        self._app_secret = app_secret
        self.host = API_HOSTS[cloud]
        self._http = http
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()

    # ── The tenant access token ─────────────────────────────────────────────

    async def tenant_token(self) -> str:
        """The app's tenant access token, bought when there is none or it is
        about to lapse."""
        async with self._token_lock:
            if self._token is not None and time.monotonic() < self._token_expires:
                return self._token
            operation = "Signing in as the app"
            response = await self._http.post(
                f"{self.host}/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": self.app_id, "app_secret": self._app_secret},
            )
            if response.status_code >= 400:
                raise _error(operation, response)
            body = self._object(operation, response)
            code = body.get("code")
            token = body.get("tenant_access_token")
            if code != 0 or not isinstance(token, str) or not token:
                # Every refusal here is of the ID and secret themselves (a
                # wrong secret, an app on the other cloud, a disabled app),
                # so it is reported as one.
                raise LarkApiError(
                    f"{operation}: Lark refused the App ID and App Secret "
                    f"(code {code}): {body.get('msg') or 'no explanation given'}",
                    status=401,
                    code=code if isinstance(code, int) else 0,
                )
            expire = body.get("expire")
            lifetime = float(expire) if isinstance(expire, int | float) else 7200.0
            self._token = token
            self._token_expires = time.monotonic() + max(60.0, lifetime - _TOKEN_MARGIN)
            return token

    def _forget_token(self, token: str) -> None:
        if self._token == token:
            self._token = None

    # ── Calls ───────────────────────────────────────────────────────────────

    @staticmethod
    def _object(operation: str, response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise LarkApiError(
                f"{operation}: Lark answered with something that is not JSON",
                status=response.status_code,
            ) from exc
        if not isinstance(body, dict):
            raise LarkApiError(
                f"{operation}: Lark answered with JSON that is not an object",
                status=response.status_code,
            )
        return body

    async def _send(
        self,
        operation: str,
        method: str,
        path: str,
        *,
        wait_out_throttle: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        """One call, with the token bought again once if Lark no longer takes
        it and a throttled call waited out once where the caller allows it."""
        retried_token = False
        retried_throttle = not wait_out_throttle
        while True:
            token = await self.tenant_token()
            response = await self._http.request(
                method,
                f"{self.host}{path}",
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
            if response.status_code < 400 and not self._refused_in_body(response):
                return response
            error = _error(operation, response)
            if error.unauthorized and not retried_token:
                self._forget_token(token)
                retried_token = True
                continue
            if error.throttled and not retried_throttle:
                logger.info("%s was throttled by Lark; waiting a moment", operation)
                await asyncio.sleep(_THROTTLE_WAIT)
                retried_throttle = True
                continue
            raise error

    @staticmethod
    def _refused_in_body(response: httpx.Response) -> bool:
        """Whether a 2xx answer says in its body that it was refused."""
        if "json" not in (response.headers.get("content-type") or ""):
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("code") not in (0, None)

    async def _data(
        self, operation: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        """A call's `data` object; empty where Lark returned none."""
        response = await self._send(operation, method, path, **kwargs)
        if not response.content:
            return {}
        data = self._object(operation, response).get("data")
        return data if isinstance(data, dict) else {}

    # ── The bot ─────────────────────────────────────────────────────────────

    async def bot_info(self) -> dict[str, Any]:
        """The app's bot: its `open_id` and `app_name`.

        Not under `data`, unlike the rest of the Open API: Lark answers this
        one with a `bot` object at the top.
        """
        operation = "Reading the app's bot"
        response = await self._send(operation, "GET", "/open-apis/bot/v3/info")
        bot = self._object(operation, response).get("bot")
        if not isinstance(bot, dict) or not bot.get("open_id"):
            raise LarkApiError(
                f"{operation}: Lark returned no bot. Turn on the Bot feature "
                "under Features in the app's settings and publish a version.",
                status=0,
            )
        return bot

    # ── People ──────────────────────────────────────────────────────────────

    async def user(self, open_id: str) -> dict[str, Any]:
        data = await self._data(
            "Reading a person",
            "GET",
            f"/open-apis/contact/v3/users/{open_id}",
            params={"user_id_type": "open_id"},
        )
        user = data.get("user")
        return user if isinstance(user, dict) else {}

    async def open_ids_by_email(self, emails: list[str]) -> dict[str, str]:
        """The open id of each address Lark knows, by address."""
        data = await self._data(
            "Finding people by email",
            "POST",
            "/open-apis/contact/v3/users/batch_get_id",
            params={"user_id_type": "open_id"},
            json={"emails": emails},
        )
        found: dict[str, str] = {}
        for entry in data.get("user_list") or []:
            if not isinstance(entry, dict):
                continue
            email = entry.get("email")
            open_id = entry.get("user_id")
            if isinstance(email, str) and isinstance(open_id, str) and open_id:
                found[email.lower()] = open_id
        return found

    # ── Chats ───────────────────────────────────────────────────────────────

    async def chat(self, chat_id: str) -> dict[str, Any]:
        return await self._data(
            "Reading a chat", "GET", f"/open-apis/im/v1/chats/{chat_id}"
        )

    async def create_chat(
        self, name: str, description: str, *, public: bool
    ) -> dict[str, Any]:
        return await self._data(
            "Creating a group",
            "POST",
            "/open-apis/im/v1/chats",
            params={"user_id_type": "open_id"},
            json={
                "name": name,
                "description": description,
                "chat_mode": "group",
                "chat_type": "public" if public else "private",
            },
        )

    async def add_members(self, chat_id: str, open_ids: list[str]) -> list[str]:
        """Add people to a group; the ids Lark would not add."""
        data = await self._data(
            "Adding people to a group",
            "POST",
            f"/open-apis/im/v1/chats/{chat_id}/members",
            params={"member_id_type": "open_id", "succeed_type": 1},
            json={"id_list": open_ids},
        )
        refused: list[str] = []
        for key in ("invalid_id_list", "not_existed_id_list"):
            refused.extend(str(i) for i in data.get(key) or [] if i)
        return refused

    async def leave_chat(self, chat_id: str) -> None:
        """Take the bot out of a group. A bot removes itself by its app id."""
        await self._send(
            "Leaving a group",
            "DELETE",
            f"/open-apis/im/v1/chats/{chat_id}/members",
            params={"member_id_type": "app_id"},
            json={"id_list": [self.app_id]},
        )

    # ── Messages ────────────────────────────────────────────────────────────

    async def message(self, message_id: str) -> dict[str, Any]:
        """One message, as the list of one Lark returns it in."""
        data = await self._data(
            "Reading a message", "GET", f"/open-apis/im/v1/messages/{message_id}"
        )
        items = data.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            return items[0]
        raise LarkApiError(
            f"Reading a message: Lark returned no message {message_id}", status=404
        )

    async def messages_since(
        self, chat_id: str, since_seconds: int, *, limit: int
    ) -> list[dict[str, Any]]:
        """A chat's messages from `since_seconds` on, oldest first, at most
        `limit` of them."""
        found: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "start_time": str(since_seconds),
            "sort_type": "ByCreateTimeAsc",
            "page_size": min(limit, 50),
        }
        while len(found) < limit:
            data = await self._data(
                "Reading a chat's messages",
                "GET",
                "/open-apis/im/v1/messages",
                params=params,
            )
            found.extend(i for i in data.get("items") or [] if isinstance(i, dict))
            token = data.get("page_token")
            if not data.get("has_more") or not isinstance(token, str) or not token:
                break
            params["page_token"] = token
        return found[:limit]

    async def send(
        self,
        receive_id_type: Literal["chat_id", "open_id"],
        receive_id: str,
        msg_type: str,
        content: dict[str, Any],
        *,
        wait_out_throttle: bool = True,
    ) -> dict[str, Any]:
        return await self._data(
            "Posting a message",
            "POST",
            "/open-apis/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            json={
                "receive_id": receive_id,
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
            wait_out_throttle=wait_out_throttle,
        )

    async def reply(
        self,
        message_id: str,
        msg_type: str,
        content: dict[str, Any],
        *,
        wait_out_throttle: bool = True,
    ) -> dict[str, Any]:
        """A reply to `message_id`. In a thread when that message is in one,
        which Lark decides by itself."""
        return await self._data(
            "Replying to a message",
            "POST",
            f"/open-apis/im/v1/messages/{message_id}/reply",
            json={
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
            wait_out_throttle=wait_out_throttle,
        )

    async def edit(
        self, message_id: str, msg_type: str, content: dict[str, Any]
    ) -> None:
        """Edit a text or post message; Lark allows twenty edits each."""
        await self._send(
            "Editing a message",
            "PUT",
            f"/open-apis/im/v1/messages/{message_id}",
            json={
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )

    async def update_card(
        self, message_id: str, card: dict[str, Any], *, wait_out_throttle: bool = True
    ) -> None:
        """Replace a card the app sent. Only a card declaring itself shared
        (`update_multi`) changes for everyone who sees it."""
        await self._send(
            "Updating a card",
            "PATCH",
            f"/open-apis/im/v1/messages/{message_id}",
            json={"content": json.dumps(card, ensure_ascii=False)},
            wait_out_throttle=wait_out_throttle,
        )

    async def delete(self, message_id: str) -> None:
        await self._send(
            "Recalling a message", "DELETE", f"/open-apis/im/v1/messages/{message_id}"
        )

    # ── Reactions ───────────────────────────────────────────────────────────

    async def add_reaction(self, message_id: str, emoji: str) -> None:
        await self._send(
            "Adding a reaction",
            "POST",
            f"/open-apis/im/v1/messages/{message_id}/reactions",
            json={"reaction_type": {"emoji_type": emoji}},
        )

    async def own_reactions(self, message_id: str, emoji: str) -> list[str]:
        """The ids of the reactions of this kind the app itself put on a
        message, which are what it may take off."""
        data = await self._data(
            "Reading a message's reactions",
            "GET",
            f"/open-apis/im/v1/messages/{message_id}/reactions",
            params={"reaction_type": emoji, "page_size": 50},
        )
        ids: list[str] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            operator = item.get("operator")
            if (
                isinstance(operator, dict)
                and operator.get("operator_type") == "app"
                and operator.get("operator_id") == self.app_id
                and item.get("reaction_id")
            ):
                ids.append(str(item["reaction_id"]))
        return ids

    async def remove_reaction(self, message_id: str, reaction_id: str) -> None:
        await self._send(
            "Removing a reaction",
            "DELETE",
            f"/open-apis/im/v1/messages/{message_id}/reactions/{reaction_id}",
        )

    # ── Files ───────────────────────────────────────────────────────────────

    async def download(
        self,
        message_id: str,
        key: str,
        kind: Literal["image", "file"],
        *,
        max_bytes: int,
    ) -> tuple[str, str, bytes]:
        """A file or image a message carries: its name, its type and its bytes.

        Stops reading the moment the file passes `max_bytes`.
        """
        operation = "Downloading a file"
        path = f"/open-apis/im/v1/messages/{message_id}/resources/{key}"
        for attempt in (1, 2):
            token = await self.tenant_token()
            async with self._http.stream(
                "GET",
                f"{self.host}{path}",
                params={"type": kind},
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    error = _error(operation, response)
                    if error.unauthorized and attempt == 1:
                        self._forget_token(token)
                        continue
                    raise error
                fallback = "image" if kind == "image" else "file"
                filename = _filename(response, fallback)
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise LarkFileTooLarge(filename, max_bytes)
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise LarkFileTooLarge(filename, max_bytes)
                    chunks.append(chunk)
                mimetype = (
                    response.headers.get("content-type") or "application/octet-stream"
                ).split(";")[0]
                return filename, mimetype, b"".join(chunks)
        raise AssertionError("unreachable")

    async def upload_image(self, filename: str, mimetype: str, data: bytes) -> str:
        found = await self._data(
            "Uploading an image",
            "POST",
            "/open-apis/im/v1/images",
            data={"image_type": "message"},
            files={"image": (filename, data, mimetype)},
        )
        key = found.get("image_key")
        if not isinstance(key, str) or not key:
            raise LarkApiError("Uploading an image: Lark returned no key", status=0)
        return key

    async def upload_file(self, filename: str, mimetype: str, data: bytes) -> str:
        found = await self._data(
            "Uploading a file",
            "POST",
            "/open-apis/im/v1/files",
            data={"file_type": _file_type(filename), "file_name": filename},
            files={"file": (filename, data, mimetype)},
        )
        key = found.get("file_key")
        if not isinstance(key, str) or not key:
            raise LarkApiError("Uploading a file: Lark returned no key", status=0)
        return key

    # ── The event socket's address ──────────────────────────────────────────

    async def socket_endpoint(self) -> dict[str, Any]:
        """Where the app's event socket is, and how Lark wants it kept.

        Asked with the app's ID and secret rather than a token: this is how
        Lark's own SDKs open the socket.
        """
        operation = "Opening the event socket"
        response = await self._http.post(
            f"{self.host}/callback/ws/endpoint",
            headers={"locale": "en"},
            json={"AppID": self.app_id, "AppSecret": self._app_secret},
        )
        if response.status_code >= 400:
            raise _error(operation, response)
        body = self._object(operation, response)
        code = body.get("code")
        if code != 0:
            raise LarkApiError(
                f"{operation}: Lark answered code {code}: "
                f"{body.get('msg') or 'no explanation given'}",
                status=response.status_code,
                code=code if isinstance(code, int) else 0,
            )
        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("URL"), str):
            raise LarkApiError(
                f"{operation}: Lark returned no socket address", status=0
            )
        return data


# What Lark calls each kind of file it shows with a viewer of its own;
# everything else is a `stream`.
_FILE_TYPES = {
    "opus": "opus",
    "mp4": "mp4",
    "pdf": "pdf",
    "doc": "doc",
    "docx": "doc",
    "xls": "xls",
    "xlsx": "xls",
    "ppt": "ppt",
    "pptx": "ppt",
}


def _file_type(filename: str) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return _FILE_TYPES.get(extension, "stream")
