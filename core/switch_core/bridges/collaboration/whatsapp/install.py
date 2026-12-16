"""Connecting a business's WhatsApp number to Switch's official app.

The counterpart to the bring-your-own connection, where an operator registers
a Meta app of their own and pastes its token, id and secret into a form. Here
the app is Switch's, registered with Meta as a Tech Provider, and a business
connects to it through Meta's Embedded Signup: a popup on a page of ours
(`signup.py`) in which the business picks or creates its WhatsApp Business
account and number, and which hands the page a code and the ids it chose.

Redeeming that is more than an OAuth exchange, and all of it is here:

1. The code becomes a token for that business alone (a business integration
   system user token).
2. `debug_token` proves the token is for our app, carries both WhatsApp
   permissions, and was granted on the account the page named: the page's
   ids are only the browser's word, the token is Meta's.
3. The number is read back from the account, so a number from some other
   account is refused.
4. The app is subscribed to the account's webhooks, which is what makes Meta
   deliver the number's messages to the official app's one address.
5. The number is registered for the Cloud API with a two-step verification
   PIN Switch makes up and keeps with the connection. Once, without retrying:
   Meta allows only a few registration attempts a week, and a refusal is
   shown to the person, who can try again.

Every event for every business arrives at that one address, signed with the
app secret, and is routed by the WhatsApp Business account it is for: the
account is the install (one per account), so a second number in an account
already connected is refused rather than routed somewhere it should not go.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from switch_core.bridges.collaboration.install import (
    PUBLIC_PATH_PREFIX,
    InboundWebhook,
    InstallGrant,
    MessagingAppInstaller,
    MessagingInstallError,
    WebhookAuthenticityError,
    WebhookEndpoint,
    WebhookPayloadError,
    WebhookRequest,
    public_url,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    SIGNATURE_HEADER,
    WhatsAppAdapter,
    sign,
)
from switch_core.bridges.collaboration.whatsapp.client import (
    GRAPH_API_URL,
    WhatsAppGraphClient,
    WhatsAppGraphError,
    appsecret_proof,
    graph_error,
)
from switch_core.bridges.collaboration.whatsapp.shared_app import WhatsAppSharedApp

logger = logging.getLogger(__name__)

#: Where the signup page is served, under the public messaging origin. Meta
#: allows Embedded Signup only on a domain listed with the app, so this is the
#: one page that ever runs it, whichever app the install started from.
SIGNUP_PATH = f"{PUBLIC_PATH_PREFIX}/whatsapp/signup"

#: The two permissions Embedded Signup grants a Tech Provider's app: reading
#: and subscribing to the account, and sending from its numbers.
REQUIRED_SCOPES = ("whatsapp_business_management", "whatsapp_business_messaging")

#: Meta's code for an access token it no longer accepts.
_INVALID_TOKEN = 190
#: Meta's code for an account the app is not subscribed to, or that is gone.
_NOT_SUBSCRIBED = 803
#: Meta's code for a call the token is no longer permitted to make, which on a
#: business account means the business has taken Switch's access away.
_PERMISSION_DENIED = 200

#: How many pages of an account's numbers are read looking for the one the
#: signup named. A hundred numbers to a page; an account with more is not one
#: this is built for, and is refused rather than read without end.
_NUMBER_PAGES = 10

#: What `phone_numbers` says of a number already registered for the Cloud API.
_CLOUD_API = "CLOUD_API"

#: Account events that mean the install is over, and how to say so. Uninstalling
#: is checked against our app's id, since the same business may uninstall some
#: other partner's app; the other two end every partner app's access.
_ENDED_BY = {
    "PARTNER_REMOVED": (
        "the business stopped sharing its WhatsApp Business account with Switch"
    ),
    "ACCOUNT_DELETED": "the WhatsApp Business account was deleted",
}
_UNINSTALLED = "PARTNER_APP_UNINSTALLED"


@dataclass(frozen=True)
class WhatsAppGrant(InstallGrant):
    """A redeemed signup: the account is the workspace, and the number and the
    PIN it was registered with go into the connection."""

    phone_number_id: str
    #: None when the number was already registered, under a PIN its business
    #: set and Switch never learns.
    two_step_pin: str | None = field(repr=False)


class WhatsAppAppInstaller(MessagingAppInstaller):
    platform: ClassVar[str] = "whatsapp"
    webhook_endpoints: ClassVar[frozenset[WebhookEndpoint]] = frozenset({"events"})
    #: Meta reports an account sharing itself with Switch while the signup is
    #: still running, before there is an install to route it to, and goes on
    #: delivering for an account whose unsubscribe failed. Counted, not warned.
    expects_unowned_events: ClassVar[bool] = True

    def __init__(
        self,
        *,
        app: WhatsAppSharedApp,
        configuration_id: str,
        verify_token: str,
        public_origin: str,
    ) -> None:
        self._app = app
        self._configuration_id = configuration_id
        self._verify_token = verify_token
        self._public_origin = public_origin

    @property
    def app_id(self) -> str:
        return self._app.app_id

    @property
    def configuration_id(self) -> str:
        return self._configuration_id

    # ── Installing ───────────────────────────────────────────────────────────

    def authorize_url(self, *, state: str, redirect_uri: str) -> str:
        """The signup page, carrying the state. Meta's own consent is the
        Embedded Signup popup the page opens, so there is no URL of Meta's to
        send the browser to."""
        return (
            f"{public_url(self._public_origin, SIGNUP_PATH)}?"
            f"{urlencode({'state': state})}"
        )

    async def redeem(self, *, code: str, redirect_uri: str) -> InstallGrant:
        raise MessagingInstallError(
            "WhatsApp is connected through Switch's signup page, which sends the "
            "WhatsApp Business account and number along with the code; an OAuth "
            "callback carries neither. Start again from Switch."
        )

    async def redeem_signup(
        self, *, code: str, waba_id: str, phone_number_id: str
    ) -> WhatsAppGrant:
        """Turn a finished Embedded Signup into a connection's grant.

        Raise :class:`MessagingInstallError`, in words for the person at the
        signup page, for anything short of a number Switch can send from.
        """
        if not waba_id.isdigit() or not phone_number_id.isdigit():
            raise MessagingInstallError(
                "The signup did not name a WhatsApp Business account and phone "
                "number. Connect again from Switch."
            )
        async with httpx.AsyncClient(timeout=30) as http:
            try:
                token = await self._exchange(http, code)
                described = await WhatsAppGraphClient(
                    http=http,
                    token=token,
                    app_secret=self._app.app_secret,
                    phone_number_id=phone_number_id,
                ).token_info(app_id=self._app.app_id)
                scopes = self._check_token(described, waba_id)
                number = await self._number_in_account(
                    http, token, waba_id, phone_number_id
                )
                subscribed = await self._call(
                    http, "POST", f"{waba_id}/subscribed_apps", token
                )
                if subscribed.get("success") is not True:
                    raise MessagingInstallError(
                        "Meta did not subscribe Switch to WhatsApp Business "
                        f"account {waba_id}, so no message would reach it. "
                        "Connect again from Switch."
                    )
                pin = await self._register(http, token, number)
            except WhatsAppGraphError as error:
                raise MessagingInstallError(
                    f"Meta refused the signup: {error}."
                ) from error
            except httpx.RequestError as error:
                raise MessagingInstallError(
                    f"Could not reach Meta to finish the signup ({error!r}). "
                    "Connect again from Switch."
                ) from error
        return WhatsAppGrant(
            external_workspace_id=waba_id,
            workspace_name=_number_name(number),
            bot_token=token,
            scopes=",".join(scopes),
            platform_data={
                "phone_number_id": phone_number_id,
                "display_phone_number": str(number.get("display_phone_number") or ""),
            },
            phone_number_id=phone_number_id,
            two_step_pin=pin,
        )

    async def _exchange(self, http: httpx.AsyncClient, code: str) -> str:
        """The business's token for the code. No `redirect_uri`: the code came
        from the JavaScript SDK, which used none."""
        response = await http.get(
            f"{GRAPH_API_URL}/oauth/access_token",
            params={
                "client_id": self._app.app_id,
                "client_secret": self._app.app_secret,
                "code": code,
            },
        )
        if response.is_error:
            error = graph_error(response)
            raise MessagingInstallError(
                f"Meta refused the signup code: {error}. A code works once and "
                "for five minutes; connect again from Switch."
            )
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise MessagingInstallError(
                "Meta accepted the signup code without returning a token. "
                "Connect again from Switch."
            )
        return token

    def _check_token(self, described: Mapping[str, Any], waba_id: str) -> list[str]:
        """Refuse a token that is not this app's, lacks a permission, was not
        granted on `waba_id`, or will expire. Return its scopes."""
        if not described.get("is_valid"):
            raise MessagingInstallError(
                "Meta says the token from the signup is not valid. Connect again "
                "from Switch."
            )
        if str(described.get("app_id")) != self._app.app_id:
            raise MessagingInstallError(
                f"The signup granted a token for Meta app {described.get('app_id')}, "
                "not Switch's. Connect again from Switch."
            )
        scopes = [str(scope) for scope in described.get("scopes") or []]
        missing = [scope for scope in REQUIRED_SCOPES if scope not in scopes]
        if missing:
            raise MessagingInstallError(
                f"The signup did not grant Switch {' or '.join(missing)}, which "
                "it needs to read and send messages. Connect again and allow "
                "everything Switch asks for."
            )
        targets: dict[str, set[str]] = {}
        for granted in described.get("granular_scopes") or []:
            if isinstance(granted, dict) and "target_ids" in granted:
                targets[str(granted.get("scope"))] = {
                    str(target) for target in granted.get("target_ids") or []
                }
        # Management always names the accounts it was granted on; messaging
        # is checked the same way where Meta lists them for it too.
        refused = [
            scope
            for scope in REQUIRED_SCOPES
            if (scope in targets or scope == "whatsapp_business_management")
            and waba_id not in targets.get(scope, set())
        ]
        if refused:
            raise MessagingInstallError(
                f"The signup did not share WhatsApp Business account {waba_id} "
                "with Switch. Connect again and choose that account."
            )
        expires_at = described.get("expires_at")
        if isinstance(expires_at, int) and expires_at > 0:
            when = datetime.fromtimestamp(expires_at, UTC).strftime("%Y-%m-%d")
            raise MessagingInstallError(
                f"The signup granted a token that expires on {when}, and Switch "
                "has no way to renew it. This deployment's Embedded Signup "
                "configuration must issue tokens that never expire (Token "
                "expiration: Never, in Facebook Login for Business → "
                "Configurations); ask its operator."
            )
        return scopes

    async def _number_in_account(
        self, http: httpx.AsyncClient, token: str, waba_id: str, phone_number_id: str
    ) -> dict[str, Any]:
        """The signup's number as its account lists it, or refuse it."""
        params: dict[str, str] = {
            "fields": "id,display_phone_number,verified_name,platform_type",
            "limit": "100",
        }
        for _ in range(_NUMBER_PAGES):
            page = await self._call(
                http, "GET", f"{waba_id}/phone_numbers", token, params=params
            )
            for number in page.get("data") or []:
                if (
                    isinstance(number, dict)
                    and str(number.get("id")) == phone_number_id
                ):
                    return number
            paging = page.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not after:
                break
            params = {**params, "after": str(after)}
        raise MessagingInstallError(
            f"Phone number {phone_number_id} is not in WhatsApp Business account "
            f"{waba_id}. Connect again from Switch."
        )

    async def _register(
        self, http: httpx.AsyncClient, token: str, number: Mapping[str, Any]
    ) -> str | None:
        """Register the number for the Cloud API, and return the PIN it was
        registered with; None for a number already registered, which keeps
        the PIN its business set."""
        phone_number_id = str(number["id"])
        if number.get("platform_type") == _CLOUD_API:
            logger.info(
                "WhatsApp number %s is already registered for the Cloud API; "
                "connecting it as it is",
                phone_number_id,
            )
            return None
        pin = f"{secrets.randbelow(1_000_000):06d}"
        registered = await self._call(
            http,
            "POST",
            f"{phone_number_id}/register",
            token,
            body={"messaging_product": "whatsapp", "pin": pin},
        )
        if registered.get("success") not in (True, "true"):
            raise MessagingInstallError(
                f"Meta did not register phone number {phone_number_id} for the "
                "Cloud API, so Switch could not send from it. Connect again from "
                "Switch."
            )
        return pin

    async def _call(
        self,
        http: httpx.AsyncClient,
        method: str,
        path: str,
        token: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> dict[str, Any]:
        """One Graph call with the business's token, carrying the app's proof
        as every call to the official app does."""
        response = await http.request(
            method,
            f"{GRAPH_API_URL}/{path}",
            params={
                **(params or {}),
                "appsecret_proof": appsecret_proof(self._app.app_secret, token),
            },
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.is_error:
            raise graph_error(response)
        answer = response.json()
        return answer if isinstance(answer, dict) else {}

    def connection_config(self, grant: InstallGrant) -> dict[str, object]:
        if not isinstance(grant, WhatsAppGrant):
            raise MessagingInstallError(
                "a WhatsApp connection is built from a finished signup"
            )
        config: dict[str, object] = {
            "event_delivery": "shared",
            "access_token": grant.bot_token,
            "phone_number_id": grant.phone_number_id,
            "waba_id": grant.external_workspace_id,
        }
        if grant.two_step_pin is not None:
            config["two_step_pin"] = grant.two_step_pin
        return config

    def workspace_of_bridge(
        self, connection_config: Mapping[str, object]
    ) -> str | None:
        """A connection to the official app runs on the deployment's app
        secret, so it may start only for the tenant holding its account."""
        if connection_config.get("event_delivery") != "shared":
            return None
        waba_id = connection_config.get("waba_id")
        return str(waba_id) if waba_id else None

    # ── Disconnecting ────────────────────────────────────────────────────────

    async def revoke(self, *, bot_token: str, external_workspace_id: str) -> None:
        """Unsubscribe the app from the account, so Meta stops delivering it.

        Meta has no call that revokes a business's token; the token is
        forgotten when the install ends, and the business can remove Switch
        in its Business settings. An account Switch can no longer reach is
        already let go of.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                await self._call(
                    http,
                    "DELETE",
                    f"{external_workspace_id}/subscribed_apps",
                    bot_token,
                )
        except httpx.RequestError as error:
            raise MessagingInstallError(
                "Could not reach Meta to unsubscribe Switch from WhatsApp "
                f"Business account {external_workspace_id}: {error!r}"
            ) from error
        except WhatsAppGraphError as error:
            if error.code in (_INVALID_TOKEN, _NOT_SUBSCRIBED) or error.status == 401:
                logger.info(
                    "Meta reports Switch is already off WhatsApp Business account "
                    "%s (%s); treating the unsubscribe as done",
                    external_workspace_id,
                    error,
                )
                return
            if error.code == _PERMISSION_DENIED and error.status == 403:
                logger.warning(
                    "Meta no longer lets Switch reach WhatsApp Business account "
                    "%s (%s), so the business has taken its access away; the "
                    "app may stay subscribed until the business removes it",
                    external_workspace_id,
                    error,
                )
                return
            raise MessagingInstallError(
                "Meta refused to unsubscribe Switch from WhatsApp Business "
                f"account {external_workspace_id}: {error}"
            ) from error

    # ── Webhooks ─────────────────────────────────────────────────────────────

    def unsigned_handshake(
        self, *, endpoint: WebhookEndpoint, query: Mapping[str, str]
    ) -> str | None:
        """Meta's check of the webhook address: a GET carrying the verify
        token the app's webhook was registered with, and a challenge to echo."""
        if endpoint != "events" or query.get("hub.mode") != "subscribe":
            return None
        given = query.get("hub.verify_token", "")
        if not hmac.compare_digest(given.encode(), self._verify_token.encode()):
            return None
        return query.get("hub.challenge") or None

    async def verify_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> None:
        given = headers.get(SIGNATURE_HEADER, "")
        if not given.startswith("sha256="):
            raise WebhookAuthenticityError("The request carries no sha256 signature")
        expected = sign(self._app.app_secret, body)
        if not hmac.compare_digest(given.encode(), expected.encode()):
            raise WebhookAuthenticityError(
                "The signature does not match the official app's secret"
            )

    def parse_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> list[InboundWebhook]:
        """One event per change, each a webhook body of its own.

        A body can carry changes for several accounts, and each is routed on
        its own. Each is read by the adapter's own parser, whatever its field,
        so a connection to the official app is handed exactly what a
        connection on its own app would be for the same change.
        """
        try:
            payload = json.loads(body)
        except ValueError as error:
            raise WebhookPayloadError("The webhook body is not JSON") from error
        events: list[InboundWebhook] = []
        for entry, change in _changes(payload):
            single = {
                "object": payload["object"],
                "entry": [{**entry, "changes": [change]}],
            }
            events.append(
                WhatsAppAdapter.parse_webhook(
                    WebhookRequest(
                        method="POST",
                        headers=headers,
                        query=query,
                        body=json.dumps(single).encode(),
                    )
                )
            )
        return events

    def workspace_of_event(self, payload: Mapping[str, object]) -> str:
        """The account a change is for. A partner event names it in its
        `waba_info`, its entry being the partner's business; every other
        change's entry is the account."""
        entry, change = _only_change(payload)
        value = change.get("value")
        waba_info = value.get("waba_info") if isinstance(value, dict) else None
        if isinstance(waba_info, dict) and waba_info.get("waba_id"):
            return str(waba_info["waba_id"])
        if entry.get("id"):
            return str(entry["id"])
        raise WebhookPayloadError(
            "A WhatsApp webhook entry names no WhatsApp Business account"
        )

    def revocation_of_event(self, payload: Mapping[str, object]) -> str | None:
        _, change = _only_change(payload)
        if change.get("field") != "account_update":
            return None
        value = change.get("value")
        if not isinstance(value, dict):
            return None
        event = value.get("event")
        if event == _UNINSTALLED:
            waba_info = value.get("waba_info")
            app_id = (
                waba_info.get("partner_app_id") if isinstance(waba_info, dict) else None
            )
            if app_id is not None and str(app_id) != self._app.app_id:
                return None
            return "the business uninstalled Switch's WhatsApp app"
        if isinstance(event, str) and event in _ENDED_BY:
            return _ENDED_BY[event]
        return None


def _changes(payload: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Every `(entry, change)` of a webhook body, or `WebhookPayloadError` if
    it is not a WhatsApp Business Account webhook."""
    if not isinstance(payload, dict) or payload.get("object") != (
        "whatsapp_business_account"
    ):
        raise WebhookPayloadError("Not a WhatsApp Business Account webhook")
    entries = payload.get("entry")
    if not isinstance(entries, list) or not entries:
        raise WebhookPayloadError("The webhook carries no entry")
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for entry in entries:
        changes = entry.get("changes") if isinstance(entry, dict) else None
        if not isinstance(changes, list) or not changes:
            raise WebhookPayloadError("A webhook entry carries no changes")
        for change in changes:
            if not isinstance(change, dict):
                raise WebhookPayloadError("A webhook change is not an object")
            found.append((entry, change))
    return found


def _only_change(
    payload: Mapping[str, object],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The one entry and change of an event `parse_webhook` split out."""
    changes = _changes(payload)
    if len(changes) != 1:
        raise WebhookPayloadError("An event carries more than one change")
    return changes[0]


def _number_name(number: Mapping[str, Any]) -> str:
    """How the connection is named in the operator's list: the business's
    verified name and its number, as WhatsApp shows them."""
    name = str(number.get("verified_name") or "").strip()
    display = str(number.get("display_phone_number") or "").strip()
    if name and display:
        return f"{name} ({display})"
    return name or display or f"WhatsApp number {number.get('id')}"
