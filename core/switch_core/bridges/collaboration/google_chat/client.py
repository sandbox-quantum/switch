from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, cast

import httpx

from switch_core.bridges.collaboration.google_chat.auth import GoogleAuthManager
from switch_core.bridges.collaboration.google_chat.formatting import keep_line_breaks
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
)
from switch_core.outbound import (
    GuardedAsyncClient,
    OutboundPolicy,
    guarded_async_client,
)

logger = logging.getLogger(__name__)

CHAT_API_BASE = "https://chat.googleapis.com/v1"
PUBSUB_API_BASE = "https://pubsub.googleapis.com/v1"
WORKSPACE_EVENTS_API_BASE = "https://workspaceevents.googleapis.com/v1"
# Google Chat reads a message's text as Markdown or as its older markup,
# whichever the app's configuration page picks. Every text states Markdown, so
# it is drawn the same whatever that page says.
MARKUP_SYNTAX = "MARKUP_SYNTAX_MARKDOWN"


def _format_google_error(resp: httpx.Response) -> str:
    """Format Google API error details into an actionable error message."""
    try:
        data = resp.json()
        err = data.get("error")
        if isinstance(err, dict):
            code = err.get("code", resp.status_code)
            status = err.get("status", "")
            message = err.get("message", "")
            return f"{status} (HTTP {code}): {message}".strip()
        if isinstance(err, str):
            return err
    except Exception:
        pass
    return f"HTTP {resp.status_code}: {resp.text[:300]}"


# How many times a post Google Chat answers 429 to is sent, and the longest one
# wait between two of them, so a throttled post holds its room's delivery for a
# few seconds at most before it is handed back to be posted later.
THROTTLED_ATTEMPTS = 3
MAX_THROTTLE_WAIT_SECONDS = 5.0
# The most pages one listing follows, so a page token Google keeps handing
# back cannot hold a listing forever.
MAX_LIST_PAGES = 200
# How many memberships one page of a space's member list asks for.
MEMBERS_PAGE_SIZE = 1000
# How many spaces' last write is remembered for pacing card redraws.
SPACES_PACED = 5000
# How many times an unfinished Workspace Events operation is asked about
# again, and the wait before each, before the call that started it gives up.
OPERATION_POLLS = 5
OPERATION_POLL_SECONDS = 1.0
# google.rpc.Code's names for the codes an operation's error is most likely
# to carry; any other is shown as its number.
_RPC_CODES = {
    3: "INVALID_ARGUMENT",
    5: "NOT_FOUND",
    6: "ALREADY_EXISTS",
    7: "PERMISSION_DENIED",
    8: "RESOURCE_EXHAUSTED",
    9: "FAILED_PRECONDITION",
    13: "INTERNAL",
    14: "UNAVAILABLE",
    16: "UNAUTHENTICATED",
}

# What a space's Workspace Events subscription asks for: every message and
# what later happens to it, people coming and going, and the space going away.
WORKSPACE_EVENT_TYPES = (
    "google.workspace.chat.message.v1.created",
    "google.workspace.chat.message.v1.updated",
    "google.workspace.chat.message.v1.deleted",
    "google.workspace.chat.membership.v1.created",
    "google.workspace.chat.membership.v1.deleted",
    "google.workspace.chat.space.v1.deleted",
)


class GoogleChatRefused(BridgeOperationError):
    """Google Chat answered a call with an error.

    `status` is the HTTP status, `code` Google's own name for it
    (`PERMISSION_DENIED`, `NOT_FOUND`, `RESOURCE_EXHAUSTED`) where the body
    gave one, and `retry_after` the wait a 429 asked for, in seconds.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _refused(what: str, resp: httpx.Response) -> GoogleChatRefused:
    code: str | None = None
    try:
        err = resp.json().get("error")
        if isinstance(err, dict) and isinstance(err.get("status"), str):
            code = err["status"] or None
    except Exception:
        pass
    return GoogleChatRefused(
        f"{what}: {_format_google_error(resp)}",
        status=resp.status_code,
        code=code,
        retry_after=_retry_after(resp),
    )


class GoogleChatClient:
    """Client for Google Chat, Cloud Pub/Sub, and Workspace Events APIs."""

    def __init__(
        self,
        auth_manager: GoogleAuthManager,
        *,
        http_client: GuardedAsyncClient | None = None,
        chat_api_base: str = CHAT_API_BASE,
        pubsub_api_base: str = PUBSUB_API_BASE,
        workspace_events_api_base: str = WORKSPACE_EVENTS_API_BASE,
    ) -> None:
        self.auth_manager = auth_manager
        self._given_http_client = http_client
        self._owned_http_client: GuardedAsyncClient | None = None
        self.chat_api_base = chat_api_base.rstrip("/")
        self.pubsub_api_base = pubsub_api_base.rstrip("/")
        self.workspace_events_api_base = workspace_events_api_base.rstrip("/")
        # When each space was last written to, on the monotonic clock.
        self._space_written_at: dict[str, float] = {}

    def set_outbound_policy(self, policy: OutboundPolicy) -> None:
        """The deployment's outbound policy, which every API call is held to.
        Set before the first call."""
        if self._owned_http_client is not None:
            raise RuntimeError(
                "The Google Chat client's outbound policy is already set"
            )
        self._owned_http_client = guarded_async_client(policy, timeout=30.0)

    @property
    def _http_client(self) -> GuardedAsyncClient:
        client = self._given_http_client or self._owned_http_client
        if client is None:
            raise RuntimeError("Google API called before the outbound policy was set")
        return client

    async def aclose(self) -> None:
        if self._owned_http_client is not None:
            await self._owned_http_client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        use_user_oauth: bool = False,
        params: dict[str, Any] | None = None,
        json_data: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        req_headers = dict(headers or {})
        if use_user_oauth:
            token = await self.auth_manager.get_user_token()
            if not token:
                # Fall back to service account token if user oauth is not available
                token = await self.auth_manager.get_service_account_token()
        else:
            token = await self.auth_manager.get_service_account_token()

        req_headers["Authorization"] = f"Bearer {token}"

        try:
            resp = await self._http_client.request(
                method,
                url,
                params=params,
                json=json_data,
                headers=req_headers,
            )
        except Exception as exc:
            raise BridgeOperationError(
                f"Network error calling Google API ({url}): {exc}"
            ) from exc

        if resp.status_code == 401:
            err_msg = _format_google_error(resp)
            raise BridgeCredentialError(f"Google API authentication failed: {err_msg}")

        return resp

    async def _post_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_data: Any = None,
    ) -> httpx.Response:
        """A call that writes a message, sent again after the wait Google Chat
        asks for while it answers 429, a few times and no more."""
        for attempt in range(1, THROTTLED_ATTEMPTS + 1):
            resp = await self._request(method, url, params=params, json_data=json_data)
            if resp.status_code != 429 or attempt == THROTTLED_ATTEMPTS:
                return resp
            wait = _retry_after(resp)
            await asyncio.sleep(
                min(
                    wait if wait is not None else float(attempt),
                    MAX_THROTTLE_WAIT_SECONDS,
                )
            )
        return resp

    # ── Cloud Pub/Sub API ────────────────────────────────────────────────────────

    def _normalize_subscription_path(
        self, project_id: str, subscription_id: str
    ) -> str:
        if "/" in subscription_id:
            return subscription_id
        return f"projects/{project_id}/subscriptions/{subscription_id}"

    async def get_subscription(
        self, project_id: str, subscription_id: str
    ) -> dict[str, Any]:
        """Fetch subscription metadata to verify existence and access."""
        sub_path = self._normalize_subscription_path(project_id, subscription_id)
        url = f"{self.pubsub_api_base}/{sub_path}"
        resp = await self._request("GET", url)
        if resp.status_code != 200:
            err = _format_google_error(resp)
            if resp.status_code in (403, 404):
                raise BridgeCredentialError(
                    f"Pub/Sub subscription '{sub_path}' is inaccessible or does not exist: {err}"
                )
            raise BridgeOperationError(
                f"Failed to inspect Pub/Sub subscription '{sub_path}': {err}"
            )
        return cast(dict[str, Any], resp.json())

    async def pull_pubsub_messages(
        self,
        project_id: str,
        subscription_id: str,
        max_messages: int = 10,
    ) -> list[dict[str, Any]]:
        """Pull messages from Cloud Pub/Sub subscription."""
        sub_path = self._normalize_subscription_path(project_id, subscription_id)
        url = f"{self.pubsub_api_base}/{sub_path}:pull"
        data = {"maxMessages": max_messages}
        resp = await self._request("POST", url, json_data=data)
        if resp.status_code != 200:
            err = _format_google_error(resp)
            raise BridgeOperationError(
                f"Failed to pull messages from Pub/Sub ({sub_path}): {err}"
            )
        data = cast(dict[str, Any], resp.json())
        return cast(list[dict[str, Any]], data.get("receivedMessages", []))

    async def acknowledge_pubsub_messages(
        self,
        project_id: str,
        subscription_id: str,
        ack_ids: list[str],
    ) -> None:
        """Acknowledge processed Pub/Sub messages."""
        if not ack_ids:
            return
        sub_path = self._normalize_subscription_path(project_id, subscription_id)
        url = f"{self.pubsub_api_base}/{sub_path}:acknowledge"
        resp = await self._request("POST", url, json_data={"ackIds": ack_ids})
        if resp.status_code != 200:
            err = _format_google_error(resp)
            logger.warning(
                "Failed to acknowledge Pub/Sub messages on %s: %s", sub_path, err
            )

    async def modify_ack_deadline(
        self,
        project_id: str,
        subscription_id: str,
        ack_ids: list[str],
        ack_deadline_seconds: int = 60,
    ) -> None:
        """Extend ack deadline for in-flight slow messages."""
        if not ack_ids:
            return
        sub_path = self._normalize_subscription_path(project_id, subscription_id)
        url = f"{self.pubsub_api_base}/{sub_path}:modifyAckDeadline"
        data = {
            "ackIds": ack_ids,
            "ackDeadlineSeconds": ack_deadline_seconds,
        }
        resp = await self._request("POST", url, json_data=data)
        if resp.status_code != 200:
            err = _format_google_error(resp)
            logger.debug("Failed to modify ack deadline on %s: %s", sub_path, err)

    # ── Google Chat API ──────────────────────────────────────────────────────────

    def _normalize_space_name(self, space_id: str) -> str:
        if space_id.startswith("spaces/"):
            return space_id
        return f"spaces/{space_id}"

    def _note_space_write(self, resource_name: str) -> None:
        """Remember that a space, or a message in it, was just written to."""
        parts = resource_name.split("/")
        if len(parts) >= 2 and parts[0] == "spaces":
            if len(self._space_written_at) > SPACES_PACED:
                self._space_written_at.clear()
            self._space_written_at[f"spaces/{parts[1]}"] = time.monotonic()

    def space_write_due_in(self, space_id: str, *, spacing: float) -> float:
        """Seconds until `spacing` has passed since the last write to a
        space; zero when it has."""
        written = self._space_written_at.get(self._normalize_space_name(space_id))
        if written is None:
            return 0.0
        return max(0.0, written + spacing - time.monotonic())

    async def create_message(
        self,
        space_id: str,
        *,
        text: str | None = None,
        cards_v2: list[dict[str, Any]] | None = None,
        thread_name: str | None = None,
        message_reply_option: str = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD",
        private_viewer: str | None = None,
        line_breaks_kept: bool = False,
    ) -> dict[str, Any]:
        """Post a message or card to a Google Chat space.

        With `private_viewer`, a `users/…` name, only that person and the app
        see it. `line_breaks_kept`: `text` is a part from `message_chunks`,
        which kept its line breaks before measuring it, so it is sent as it is.
        """
        space_name = self._normalize_space_name(space_id)
        url = f"{self.chat_api_base}/{space_name}/messages"
        params: dict[str, Any] = {}
        if thread_name:
            params["messageReplyOption"] = message_reply_option

        body: dict[str, Any] = {}
        if text:
            body["text"] = text if line_breaks_kept else keep_line_breaks(text)
            body["markupSyntax"] = MARKUP_SYNTAX
        if cards_v2:
            body["cardsV2"] = cards_v2
        if thread_name:
            # thread name must be in format spaces/{space}/threads/{thread}
            body["thread"] = {"name": thread_name}
        if private_viewer:
            body["privateMessageViewer"] = {"name": private_viewer}

        self._note_space_write(space_name)
        resp = await self._post_request("POST", url, params=params, json_data=body)
        if resp.status_code not in (200, 201):
            raise _refused(f"Google Chat refused create_message in {space_name}", resp)
        return cast(dict[str, Any], resp.json())

    async def get_message(self, message_name: str) -> dict[str, Any]:
        """Get a message resource by name (spaces/{space}/messages/{msg})."""
        url = f"{self.chat_api_base}/{message_name}"
        resp = await self._request("GET", url)
        if resp.status_code != 200:
            raise _refused(f"Google Chat could not fetch message {message_name}", resp)
        return cast(dict[str, Any], resp.json())

    async def patch_message(
        self,
        message_name: str,
        *,
        text: str | None = None,
        cards_v2: list[dict[str, Any]] | None = None,
        update_mask: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing message or card in Google Chat."""
        url = f"{self.chat_api_base}/{message_name}"
        masks: list[str] = []
        body: dict[str, Any] = {}
        if text is not None:
            body["text"] = keep_line_breaks(text)
            body["markupSyntax"] = MARKUP_SYNTAX
            masks.append("text")
        if cards_v2 is not None:
            body["cardsV2"] = cards_v2
            masks.append("cardsV2")

        if not update_mask:
            update_mask = ",".join(masks)

        self._note_space_write(message_name)
        resp = await self._post_request(
            "PATCH",
            url,
            params={"updateMask": update_mask},
            json_data=body,
        )
        if resp.status_code != 200:
            raise _refused(
                f"Google Chat refused patch_message for {message_name}", resp
            )
        return cast(dict[str, Any], resp.json())

    async def delete_message(self, message_name: str) -> None:
        """Delete a message posted by the bot in Google Chat."""
        url = f"{self.chat_api_base}/{message_name}"
        self._note_space_write(message_name)
        resp = await self._request("DELETE", url)
        if resp.status_code not in (200, 204):
            raise _refused(
                f"Google Chat refused delete_message for {message_name}", resp
            )

    async def download_media(
        self,
        resource_name: str,
        max_bytes: int = 20 * 1024 * 1024,
    ) -> bytes:
        """Download native Google Chat media attachment while enforcing byte ceiling."""
        url = f"{self.chat_api_base}/media/{resource_name}?alt=media"
        token = await self.auth_manager.get_service_account_token()
        headers = {"Authorization": f"Bearer {token}"}

        chunks: list[bytes] = []
        total_bytes = 0

        try:
            async with self._http_client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    err = _format_google_error(resp)
                    raise BridgeOperationError(
                        f"Failed to download Chat media {resource_name}: {err}"
                    )
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ValueError(
                            f"Attachment exceeds maximum allowed size ({max_bytes} bytes)."
                        )
                    chunks.append(chunk)
        except ValueError:
            raise
        except Exception as exc:
            raise BridgeOperationError(
                f"Error while downloading Chat media {resource_name}: {exc}"
            ) from exc

        return b"".join(chunks)

    async def get_space(self, space_id: str) -> dict[str, Any]:
        """Fetch space details."""
        space_name = self._normalize_space_name(space_id)
        url = f"{self.chat_api_base}/{space_name}"
        resp = await self._request("GET", url)
        if resp.status_code != 200:
            raise _refused(f"Google Chat could not fetch space {space_name}", resp)
        return cast(dict[str, Any], resp.json())

    async def list_spaces(self) -> list[dict[str, Any]]:
        """Every space the app is a member of."""
        url = f"{self.chat_api_base}/spaces"
        spaces: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params = {"pageToken": page_token} if page_token else None
            resp = await self._request("GET", url, params=params)
            if resp.status_code != 200:
                err = _format_google_error(resp)
                raise BridgeOperationError(f"Google Chat could not list spaces: {err}")
            data = cast(dict[str, Any], resp.json())
            spaces.extend(data.get("spaces", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                return spaces
        logger.warning(
            "Google Chat still had spaces to list after %d pages; the rest "
            "were not read.",
            MAX_LIST_PAGES,
        )
        return spaces

    async def get_member(self, space_id: str, user_name: str) -> dict[str, Any]:
        """One person's membership of a space, which carries the name Chat
        shows them by. `user_name` is their `users/…` name."""
        space_name = self._normalize_space_name(space_id)
        member_id = user_name.removeprefix("users/")
        url = f"{self.chat_api_base}/{space_name}/members/{member_id}"
        resp = await self._request("GET", url)
        if resp.status_code != 200:
            raise _refused(
                f"Google Chat could not fetch {user_name}'s membership of {space_name}",
                resp,
            )
        return cast(dict[str, Any], resp.json())

    async def list_members(self, space_id: str, *, limit: int) -> list[dict[str, Any]]:
        """The memberships of a space, up to `limit` of them. With the app's
        own credentials Google leaves out every Chat app, this one included."""
        space_name = self._normalize_space_name(space_id)
        url = f"{self.chat_api_base}/{space_name}/members"
        memberships: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params: dict[str, Any] = {"pageSize": MEMBERS_PAGE_SIZE}
            if page_token:
                params["pageToken"] = page_token
            resp = await self._request("GET", url, params=params)
            if resp.status_code != 200:
                raise _refused(
                    f"Google Chat could not list the members of {space_name}", resp
                )
            data = cast(dict[str, Any], resp.json())
            memberships.extend(data.get("memberships", []))
            page_token = data.get("nextPageToken")
            if not page_token or len(memberships) >= limit:
                break
        return memberships[:limit]

    async def _as_person(
        self, method: str, url: str, *, json_data: dict[str, Any]
    ) -> httpx.Response:
        """A call made as the person whose sign-in the connection holds, and
        never as the app: Google lets only a person create a space or add
        members to one."""
        if not self.auth_manager.has_user_oauth:
            raise BridgeCredentialError(
                "This Google Chat connection holds no person's sign-in to make "
                "the call with."
            )
        return await self._request(
            method, url, use_user_oauth=True, json_data=json_data
        )

    async def create_space(
        self, display_name: str, description: str, *, discoverable: bool
    ) -> dict[str, Any]:
        """Create a named space as the signed-in person, who becomes its
        first member. `discoverable` lets anyone in the organization find
        and join it; otherwise only people added to it see it."""
        body: dict[str, Any] = {"spaceType": "SPACE", "displayName": display_name}
        if description:
            body["spaceDetails"] = {"description": description}
        if discoverable:
            body["accessSettings"] = {"audience": "audiences/default"}
        resp = await self._as_person(
            "POST", f"{self.chat_api_base}/spaces", json_data=body
        )
        if resp.status_code not in (200, 201):
            raise _refused(
                f"Google Chat would not create the space {display_name!r}", resp
            )
        return cast(dict[str, Any], resp.json())

    async def add_member(
        self, space_id: str, member_name: str, *, app: bool
    ) -> dict[str, Any]:
        """Add someone to a space as the signed-in person: a person by their
        `users/…` name, or this app itself as `users/app`."""
        space_name = self._normalize_space_name(space_id)
        resp = await self._as_person(
            "POST",
            f"{self.chat_api_base}/{space_name}/members",
            json_data={
                "member": {"name": member_name, "type": "BOT" if app else "HUMAN"}
            },
        )
        if resp.status_code not in (200, 201):
            raise _refused(
                f"Google Chat would not add {member_name} to {space_name}", resp
            )
        return cast(dict[str, Any], resp.json())

    async def find_direct_message(self, user_name: str) -> dict[str, Any] | None:
        """The direct chat between the app and `user_name`, or None when the
        person has never opened one. An app cannot open it for them."""
        url = f"{self.chat_api_base}/spaces:findDirectMessage"
        resp = await self._request("GET", url, params={"name": user_name})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise _refused(
                f"Google Chat could not look up the direct chat with {user_name}", resp
            )
        return cast(dict[str, Any], resp.json())

    async def leave_space(self, space_id: str) -> None:
        """Remove the calling app's own membership of a space.

        `members/app` is the Chat API's name for the calling app's membership.
        """
        space_name = self._normalize_space_name(space_id)
        url = f"{self.chat_api_base}/{space_name}/members/app"
        resp = await self._request("DELETE", url)
        if resp.status_code not in (200, 204):
            raise _refused(
                f"Google Chat could not remove the app from {space_name}", resp
            )

    # ── Google Workspace Events API ──────────────────────────────────────────────

    async def _finished_operation(
        self, operation: dict[str, Any], what: str
    ) -> dict[str, Any]:
        """The Subscription a Workspace Events operation ended with.

        Creating or changing a subscription answers with a long-running
        Operation: the subscription is its `response` once it is `done`, and
        an `error` in its place says it failed. One not done yet is asked
        about again, a few times, and a call that is still unfinished after
        that fails, since nothing yet says whether the change was made.
        """
        for _ in range(OPERATION_POLLS):
            if operation.get("done"):
                break
            name = str(operation.get("name") or "")
            if not name:
                raise BridgeOperationError(
                    f"{what}: Google answered with an unfinished operation and "
                    "no name to ask about it by."
                )
            await asyncio.sleep(OPERATION_POLL_SECONDS)
            resp = await self._request(
                "GET", f"{self.workspace_events_api_base}/{name}", use_user_oauth=True
            )
            if resp.status_code != 200:
                raise BridgeOperationError(
                    f"{what}: could not read operation {name}: "
                    f"{_format_google_error(resp)}"
                )
            operation = cast(dict[str, Any], resp.json())
        if not operation.get("done"):
            raise BridgeOperationError(
                f"{what}: operation {operation.get('name')} had not finished "
                f"after {OPERATION_POLLS} checks."
            )
        error = operation.get("error")
        if error:
            detail = error if isinstance(error, dict) else {"message": error}
            code = detail.get("code")
            status = _RPC_CODES.get(code) if isinstance(code, int) else None
            raise BridgeOperationError(
                f"{what}: {status or f'code {code}'}: {detail.get('message')}"
            )
        subscription = operation.get("response")
        if not isinstance(subscription, dict) or not subscription.get("name"):
            raise BridgeOperationError(
                f"{what}: the finished operation carried no subscription."
            )
        return subscription

    async def create_workspace_events_subscription(
        self,
        space_id: str,
        pubsub_topic: str,
        *,
        include_resource: bool = True,
    ) -> dict[str, Any]:
        """Create a Google Workspace Events space subscription for chat
        events, and return it once Google has finished making it."""
        space_name = self._normalize_space_name(space_id)
        target_resource = f"//chat.googleapis.com/{space_name}"
        url = f"{self.workspace_events_api_base}/subscriptions"
        body: dict[str, Any] = {
            "targetResource": target_resource,
            "eventTypes": list(WORKSPACE_EVENT_TYPES),
            "notificationEndpoint": {
                "pubsubTopic": pubsub_topic,
            },
            "payloadOptions": {
                "includeResource": include_resource,
            },
        }
        resp = await self._request("POST", url, use_user_oauth=True, json_data=body)
        if resp.status_code not in (200, 201):
            err = _format_google_error(resp)
            raise BridgeOperationError(
                f"Failed to create Workspace Events subscription for {space_name}: {err}"
            )
        return await self._finished_operation(
            cast(dict[str, Any], resp.json()),
            f"Failed to create Workspace Events subscription for {space_name}",
        )

    async def patch_workspace_events_subscription_ttl(
        self,
        subscription_name: str,
        ttl_seconds: int = 14400,
    ) -> dict[str, Any]:
        """Renew a Google Workspace Events subscription TTL before expiration."""
        url = f"{self.workspace_events_api_base}/{subscription_name}"
        body = {"ttl": f"{ttl_seconds}s"}
        resp = await self._request(
            "PATCH",
            url,
            use_user_oauth=True,
            params={"updateMask": "ttl"},
            json_data=body,
        )
        if resp.status_code != 200:
            err = _format_google_error(resp)
            raise BridgeOperationError(
                f"Failed to renew Workspace Events subscription {subscription_name}: {err}"
            )
        return await self._finished_operation(
            cast(dict[str, Any], resp.json()),
            f"Failed to renew Workspace Events subscription {subscription_name}",
        )

    async def patch_workspace_events_subscription_event_types(
        self, subscription_name: str
    ) -> dict[str, Any]:
        """Have an existing subscription deliver `WORKSPACE_EVENT_TYPES`, for
        one made when the bridge asked for fewer."""
        url = f"{self.workspace_events_api_base}/{subscription_name}"
        resp = await self._request(
            "PATCH",
            url,
            use_user_oauth=True,
            params={"updateMask": "eventTypes"},
            json_data={"eventTypes": list(WORKSPACE_EVENT_TYPES)},
        )
        if resp.status_code != 200:
            err = _format_google_error(resp)
            raise BridgeOperationError(
                f"Failed to change the event types of Workspace Events subscription {subscription_name}: {err}"
            )
        return await self._finished_operation(
            cast(dict[str, Any], resp.json()),
            "Failed to change the event types of Workspace Events "
            f"subscription {subscription_name}",
        )

    async def list_workspace_events_subscriptions(
        self,
        *,
        event_types: list[str] | None = None,
        target_resource: str | None = None,
    ) -> list[dict[str, Any]]:
        """List Google Workspace Events subscriptions with optional filtering."""
        url = f"{self.workspace_events_api_base}/subscriptions"
        filters: list[str] = []
        if event_types:
            et_filter = " OR ".join(f'event_types:"{et}"' for et in event_types)
            filters.append(f"({et_filter})" if len(event_types) > 1 else et_filter)
        else:
            filters.append('event_types:"google.workspace.chat.message.v1.created"')

        if target_resource:
            filters.append(f'target_resource="{target_resource}"')

        subscriptions: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params = {"filter": " AND ".join(filters)}
            if page_token:
                params["pageToken"] = page_token
            resp = await self._request("GET", url, use_user_oauth=True, params=params)
            if resp.status_code != 200:
                err = _format_google_error(resp)
                raise BridgeOperationError(
                    f"Failed to list Workspace Events subscriptions: {err}"
                )
            data = cast(dict[str, Any], resp.json())
            subscriptions.extend(data.get("subscriptions", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                return subscriptions
        logger.warning(
            "Google still had Workspace Events subscriptions to list after %d "
            "pages; the rest were not read.",
            MAX_LIST_PAGES,
        )
        return subscriptions

    async def delete_workspace_events_subscription(
        self, subscription_name: str
    ) -> None:
        """Delete a Workspace Events subscription."""
        url = f"{self.workspace_events_api_base}/{subscription_name}"
        resp = await self._request("DELETE", url, use_user_oauth=True)
        if resp.status_code not in (200, 204):
            err = _format_google_error(resp)
            logger.warning(
                "Failed to delete Workspace Events subscription %s: %s",
                subscription_name,
                err,
            )
