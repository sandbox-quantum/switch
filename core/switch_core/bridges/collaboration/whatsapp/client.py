"""A thin client for the parts of Meta's Graph API the WhatsApp bridge uses.

Sending, uploading and downloading media, and reading the phone number back to
check the credentials. Nothing here knows about Switch: it turns a Graph call
into a value or a `WhatsAppGraphError`, and the adapter decides what either
means for a room.

The `httpx.AsyncClient` is handed in, so the bridge owns its lifetime and a
test can put a `MockTransport` under it.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx

from switch_core.bridges.collaboration.inbound_files import read_capped

#: The one Graph API version every call is made against. Meta retires a
#: version two years after it ships; moving off it is changing this line.
GRAPH_API_VERSION = "v26.0"
GRAPH_API_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


class WhatsAppGraphError(Exception):
    """Meta refused a Graph API call, in its own words.

    `code` is Meta's error code, which is what Meta says to branch on
    (`errors.send_failure`); `message` and `details` are its explanation,
    carried so an operator reads what the platform said rather than a status
    line.
    """

    def __init__(
        self,
        *,
        status: int,
        code: int | None,
        error_type: str | None,
        message: str,
        details: str | None,
    ) -> None:
        super().__init__(f"{message} (code {code})" if code is not None else message)
        self.status = status
        self.code = code
        self.error_type = error_type
        self.message = message
        self.details = details


def graph_error(response: httpx.Response) -> WhatsAppGraphError:
    """The `WhatsAppGraphError` a failed Graph response describes."""
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return WhatsAppGraphError(
            status=response.status_code,
            code=None,
            error_type=None,
            message=f"Graph API answered HTTP {response.status_code}",
            details=None,
        )
    error_data = error.get("error_data")
    details = error_data.get("details") if isinstance(error_data, dict) else None
    code = error.get("code")
    return WhatsAppGraphError(
        status=response.status_code,
        code=code if isinstance(code, int) else None,
        error_type=str(error["type"]) if error.get("type") else None,
        message=str(error.get("message") or f"HTTP {response.status_code}"),
        details=str(details) if details else None,
    )


def appsecret_proof(app_secret: str, access_token: str) -> str:
    """The access token signed with the app secret, as Graph checks it."""
    return hmac.new(
        app_secret.encode(), access_token.encode(), hashlib.sha256
    ).hexdigest()


class WhatsAppGraphClient:
    """One business phone number's calls to the Graph API.

    Every Graph call carries `appsecret_proof`, so an app that requires it
    (App settings → Advanced → Require App Secret) accepts each of them, not
    only the check made when the connection is saved.
    """

    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        token: str,
        app_secret: str,
        phone_number_id: str,
    ) -> None:
        self._http = http
        self._access_token = token
        self._app_secret = app_secret
        self._phone_number_id = phone_number_id
        self._proof = {"appsecret_proof": appsecret_proof(app_secret, token)}

    @property
    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access_token}"}

    def _json(self, response: httpx.Response) -> dict[str, Any]:
        if response.is_error:
            raise graph_error(response)
        body = response.json()
        if not isinstance(body, dict):
            raise WhatsAppGraphError(
                status=response.status_code,
                code=None,
                error_type=None,
                message="Graph API answered with something other than an object",
                details=None,
            )
        return body

    async def phone_number(self) -> dict[str, Any]:
        """The phone number's display number and verified name.

        Graph refuses a call whose proof does not match, so a wrong app secret
        is caught here rather than as every webhook failing its signature.
        """
        response = await self._http.get(
            f"{GRAPH_API_URL}/{self._phone_number_id}",
            params={"fields": "display_phone_number,verified_name", **self._proof},
            headers=self._auth,
        )
        return self._json(response)

    async def token_info(self, *, app_id: str) -> dict[str, Any]:
        """What Graph knows about the access token: the app it was issued
        for, whether it is still valid, and its scopes.

        Asked with the app's own access token (its id and secret), so the
        answer also proves the app secret belongs to `app_id`.
        """
        response = await self._http.get(
            f"{GRAPH_API_URL}/debug_token",
            params={"input_token": self._access_token},
            headers={"Authorization": f"Bearer {app_id}|{self._app_secret}"},
        )
        data = self._json(response).get("data")
        if not isinstance(data, dict):
            raise WhatsAppGraphError(
                status=response.status_code,
                code=None,
                error_type=None,
                message="Graph API described the token without a data object",
                details=None,
            )
        return data

    async def send(self, payload: dict[str, Any]) -> str:
        """Post one message (or status) and return the `wamid` Meta gave it."""
        response = await self._http.post(
            f"{GRAPH_API_URL}/{self._phone_number_id}/messages",
            params=self._proof,
            json={"messaging_product": "whatsapp", **payload},
            headers=self._auth,
        )
        body = self._json(response)
        messages = body.get("messages")
        if isinstance(messages, list) and messages and "id" in messages[0]:
            return str(messages[0]["id"])
        raise WhatsAppGraphError(
            status=response.status_code,
            code=None,
            error_type=None,
            message="Graph API accepted the message without returning its id",
            details=None,
        )

    async def mark_read(self, message_id: str, *, typing: bool) -> None:
        """Mark a received message read, and show the typing indicator with it.

        The typing indicator is tied to a received message and lasts until
        the next reply or 25 seconds, whichever is first.
        """
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        if typing:
            payload["typing_indicator"] = {"type": "text"}
        response = await self._http.post(
            f"{GRAPH_API_URL}/{self._phone_number_id}/messages",
            params=self._proof,
            json=payload,
            headers=self._auth,
        )
        self._json(response)

    async def upload_media(self, *, filename: str, mimetype: str, data: bytes) -> str:
        """Upload a file and return the media id a message can carry."""
        response = await self._http.post(
            f"{GRAPH_API_URL}/{self._phone_number_id}/media",
            params=self._proof,
            data={"messaging_product": "whatsapp", "type": mimetype},
            files={"file": (filename, data, mimetype)},
            headers=self._auth,
        )
        body = self._json(response)
        if "id" not in body:
            raise WhatsAppGraphError(
                status=response.status_code,
                code=None,
                error_type=None,
                message="Graph API accepted the upload without returning its id",
                details=None,
            )
        return str(body["id"])

    async def media_info(self, media_id: str) -> dict[str, Any]:
        """Where a received file can be downloaded from, its type and size.

        The URL it gives expires after five minutes, so it is fetched right
        before the download rather than kept.
        """
        response = await self._http.get(
            f"{GRAPH_API_URL}/{media_id}",
            params={"phone_number_id": self._phone_number_id, **self._proof},
            headers=self._auth,
        )
        return self._json(response)

    async def download(self, url: str, *, max_bytes: int) -> bytes:
        """The bytes at a media URL from `media_info`, refusing more than
        `max_bytes` without reading them all.

        The URL is Meta's media host rather than a Graph endpoint, and is
        already signed, so it takes the token but no proof.
        """
        async with self._http.stream("GET", url, headers=self._auth) as response:
            if response.is_error:
                await response.aread()
                raise graph_error(response)
            return await read_capped(response.aiter_bytes(), max_bytes)

    # ── Groups ───────────────────────────────────────────────────────────────

    async def create_group(self, *, subject: str, description: str) -> str:
        """Ask for a new group that lets people in only once approved, and
        return the request's id. The group is made afterwards: its id and
        invite link arrive in a `group_lifecycle_update` webhook carrying the
        same request id."""
        response = await self._http.post(
            f"{GRAPH_API_URL}/{self._phone_number_id}/groups",
            params=self._proof,
            json={
                "messaging_product": "whatsapp",
                "subject": subject,
                "description": description,
                "join_approval_mode": "approval_required",
            },
            headers=self._auth,
        )
        body = self._json(response)
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise WhatsAppGraphError(
                status=response.status_code,
                code=None,
                error_type=None,
                message="Graph API took the group without returning a request id",
                details=None,
            )
        return request_id

    async def group_info(self, group_id: str, *, fields: str) -> dict[str, Any]:
        """A group's `fields`, such as its participants."""
        response = await self._http.get(
            f"{GRAPH_API_URL}/{group_id}",
            params={"fields": fields, **self._proof},
            headers=self._auth,
        )
        return self._json(response)

    async def groups(self) -> list[dict[str, Any]]:
        """Every active group of the phone number, a page of 1024 at a time
        (the most Graph gives), following its cursors."""
        found: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 1024, **self._proof}
            if after is not None:
                params["after"] = after
            response = await self._http.get(
                f"{GRAPH_API_URL}/{self._phone_number_id}/groups",
                params=params,
                headers=self._auth,
            )
            body = self._json(response)
            data = body.get("data")
            # The list is under `data`, or under `data.groups` as the
            # reference's schema draws it.
            if isinstance(data, dict):
                data = data.get("groups")
            found.extend(item for item in data or [] if isinstance(item, dict))
            after = ((body.get("paging") or {}).get("cursors") or {}).get("after")
            if not after or not (body.get("paging") or {}).get("next"):
                return found

    async def delete_group(self, group_id: str) -> None:
        """Delete a group, taking everyone out of it, the business included."""
        response = await self._http.delete(
            f"{GRAPH_API_URL}/{group_id}", params=self._proof, headers=self._auth
        )
        self._json(response)

    async def invite_link(self, group_id: str) -> str:
        """The group's current invite link."""
        response = await self._http.get(
            f"{GRAPH_API_URL}/{group_id}/invite_link",
            params=self._proof,
            headers=self._auth,
        )
        link = self._json(response).get("invite_link")
        if not isinstance(link, str) or not link:
            raise WhatsAppGraphError(
                status=response.status_code,
                code=None,
                error_type=None,
                message="Graph API answered without the group's invite link",
                details=None,
            )
        return link

    async def join_requests(self, group_id: str) -> list[dict[str, Any]]:
        """The requests waiting to join a group, following Graph's cursors."""
        found: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = dict(self._proof)
            if after is not None:
                params["after"] = after
            response = await self._http.get(
                f"{GRAPH_API_URL}/{group_id}/join_requests",
                params=params,
                headers=self._auth,
            )
            body = self._json(response)
            found.extend(
                item for item in body.get("data") or [] if isinstance(item, dict)
            )
            paging = body.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not after or not paging.get("next"):
                return found

    async def answer_join_requests(
        self, group_id: str, join_request_ids: list[str], *, approve: bool
    ) -> dict[str, Any]:
        """Approve or reject requests to join a group. Graph answers with the
        requests it settled and, under `failed_join_requests`, the ones it
        could not, each with its errors."""
        response = await self._http.request(
            "POST" if approve else "DELETE",
            f"{GRAPH_API_URL}/{group_id}/join_requests",
            params=self._proof,
            json={"messaging_product": "whatsapp", "join_requests": join_request_ids},
            headers=self._auth,
        )
        return self._json(response)

    async def remove_participants(self, group_id: str, user_ids: list[str]) -> None:
        """Ask for people to be taken out of a group, by their user ids. Taken
        out afterwards: a `group_participants_update` webhook says who was and
        who was not."""
        response = await self._http.request(
            "DELETE",
            f"{GRAPH_API_URL}/{group_id}/participants",
            params=self._proof,
            json={
                "messaging_product": "whatsapp",
                "participants": [{"user_id": user_id} for user_id in user_ids],
            },
            headers=self._auth,
        )
        self._json(response)

    async def official_business_account(self) -> dict[str, Any]:
        """The phone number's Official Business Account standing: its
        `oba_status`, which WhatsApp's Groups API needs APPROVED."""
        response = await self._http.get(
            f"{GRAPH_API_URL}/{self._phone_number_id}",
            params={"fields": "official_business_account", **self._proof},
            headers=self._auth,
        )
        standing = self._json(response).get("official_business_account")
        return standing if isinstance(standing, dict) else {}

    async def app_subscriptions(self, *, app_id: str) -> list[dict[str, Any]]:
        """The app's webhook subscriptions, each an object type with the
        fields it delivers. Asked with the app's own access token, which
        alone may read them."""
        response = await self._http.get(
            f"{GRAPH_API_URL}/{app_id}/subscriptions",
            headers={"Authorization": f"Bearer {app_id}|{self._app_secret}"},
        )
        return [
            item
            for item in self._json(response).get("data") or []
            if isinstance(item, dict)
        ]
