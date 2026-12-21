"""Connecting a Google Workspace organisation to the shared Google Chat app.

The counterpart of a Chat app a workspace registers for itself
(`docs/messaging-platforms/google-chat.md`). The shared app is installed in
Google, from the Google Workspace Marketplace, by the organisation's admin.
What happens here is the other half: a Switch workspace admin says which
Google organisation their workspace is connected to, by signing in with
Google from Switch.

Three things about it are Google's, and they shape everything below:

- **No token per install.** The shared app's one service account signs in
  for every organisation, so the grant is tokenless, as Discord's and Teams'
  are, and nothing from the sign-in is kept.
- **The organisation is read from Google, not from the redirect.** The
  sign-in's access token is used once, to ask Google's Admin SDK which
  customer the signed-in person belongs to. Nothing the browser sent back
  names the organisation.
- **Only an admin of the organisation may connect it.** The Admin SDK
  answers that question for an administrator and refuses everyone else, so
  asking it is also the check. Without it, any employee of an organisation
  whose admin had installed the app could connect the organisation's chat to
  a Switch workspace of their own, and be handed every message the app sees
  there.

Google delivers the app's events over Cloud Pub/Sub, which Switch pulls
(`shared_app.py`), so the app posts to no webhook of ours.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from switch_core.bridges.collaboration.install import (
    InboundWebhook,
    InstallGrant,
    MessagingAppInstaller,
    MessagingInstallError,
    WebhookEndpoint,
)
from switch_core.outbound import OutboundPolicy, guarded_async_client

logger = logging.getLogger(__name__)

PLATFORM = "google_chat"

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
#: The signed-in person's own organisation, as the Admin SDK names it.
CUSTOMER_URL = "https://admin.googleapis.com/admin/directory/v1/customers/my_customer"
#: Read-only access to the organisation's customer record: its id and its
#: primary domain. The one thing the sign-in is for.
CUSTOMER_SCOPE = "https://www.googleapis.com/auth/admin.directory.customer.readonly"

_REQUEST_TIMEOUT_SECONDS = 30.0

_NO_WEBHOOK = (
    "the shared Google Chat app has no webhook; its events arrive over Cloud Pub/Sub"
)


class GoogleChatAppInstaller(MessagingAppInstaller):
    platform: ClassVar[str] = PLATFORM
    # Google delivers over Cloud Pub/Sub, so the app posts to no webhook and
    # every `/messaging/google_chat/*` request but the sign-in's redirect is
    # answered as if nothing were here.
    webhook_endpoints: ClassVar[frozenset[WebhookEndpoint]] = frozenset()

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        outbound_policy: OutboundPolicy,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._outbound_policy = outbound_policy

    # ── Connecting ───────────────────────────────────────────────────────────

    def authorize_url(self, *, state: str, redirect_uri: str) -> str:
        return f"{AUTHORIZE_URL}?" + urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": CUSTOMER_SCOPE,
                "state": state,
                # Nothing is kept from the sign-in, so no refresh token is
                # asked for.
                "access_type": "online",
                # Always ask which account: an admin often has a personal
                # Google account signed in beside the organisation's.
                "prompt": "select_account",
            }
        )

    async def redeem(self, *, code: str, redirect_uri: str) -> InstallGrant:
        """Exchange the sign-in's code, and ask Google which organisation the
        person who signed in administers.

        Returns a tokenless grant. The access token is used for the one
        question and dropped.
        """
        async with guarded_async_client(
            self._outbound_policy, timeout=_REQUEST_TIMEOUT_SECONDS
        ) as http:
            access_token = await self._exchange(
                http, code=code, redirect_uri=redirect_uri
            )
            customer = await self._administered_customer(http, access_token)

        customer_id = customer.get("id")
        if not isinstance(customer_id, str) or not customer_id:
            raise MessagingInstallError(
                "Google accepted the sign-in but named no organisation, so "
                "there is nothing to connect. Nothing was saved."
            )
        domain = customer.get("customerDomain")
        return InstallGrant(
            external_workspace_id=customer_id,
            workspace_name=domain
            if isinstance(domain, str) and domain
            else customer_id,
            # The one that makes this a Google Chat grant: no per-install
            # token. The shared app's service account is deployment config.
            bot_token=None,
            scopes=CUSTOMER_SCOPE,
            platform_data={},
        )

    async def _exchange(
        self, http: httpx.AsyncClient, *, code: str, redirect_uri: str
    ) -> str:
        response = await http.post(
            TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        )
        payload = _json_object(response)
        if response.status_code != httpx.codes.OK:
            raise MessagingInstallError(
                f"Google refused the sign-in ({response.status_code}): "
                f"{_error_name(payload)}. Nothing was saved."
            )
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise MessagingInstallError(
                "Google accepted the sign-in but returned no access token, so "
                "the organisation cannot be read. Nothing was saved."
            )
        granted = str(payload.get("scope") or "").split()
        if CUSTOMER_SCOPE not in granted:
            raise MessagingInstallError(
                "The Google sign-in did not allow Switch to see which "
                "organisation you administer, so there is nothing to connect. "
                "Sign in again and leave that permission ticked. Nothing was "
                "saved."
            )
        return access_token

    async def _administered_customer(
        self, http: httpx.AsyncClient, access_token: str
    ) -> dict[str, Any]:
        """The customer record of the organisation the signed-in person
        administers.

        Google answers this for an administrator of a Google Workspace
        organisation. It refuses a member who is not one, and an account that
        belongs to no organisation, and either refusal ends the connection.
        """
        response = await http.get(
            CUSTOMER_URL, headers={"Authorization": f"Bearer {access_token}"}
        )
        if response.status_code in (
            httpx.codes.FORBIDDEN,
            httpx.codes.NOT_FOUND,
            httpx.codes.BAD_REQUEST,
        ):
            raise MessagingInstallError(
                "Only an administrator of a Google Workspace organisation can "
                "connect it to Switch, and Google says the account you signed "
                "in with is not one. Ask an administrator of your Google "
                "Workspace to connect it. Nothing was saved."
            )
        payload = _json_object(response)
        if response.status_code != httpx.codes.OK:
            raise MessagingInstallError(
                "Google could not say which organisation you administer "
                f"({response.status_code}): {_error_name(payload)}. Nothing was "
                "saved."
            )
        return payload

    def connection_config(self, grant: InstallGrant) -> dict[str, object]:
        return {
            "customer_id": grant.external_workspace_id,
            # What makes the bridge one on the shared app: it holds no
            # credential and pulls no subscription. Left out, the config would
            # validate as a bridge on the workspace's own app that is missing
            # its service account.
            "event_delivery": "shared",
        }

    def workspace_of_bridge(
        self, connection_config: Mapping[str, object]
    ) -> str | None:
        if connection_config.get("event_delivery") != "shared":
            return None
        customer_id = connection_config.get("customer_id")
        return str(customer_id) if customer_id else None

    def describe_callback_error(self, *, error: str, description: str | None) -> str:
        if error == "access_denied":
            return (
                "The Google sign-in was cancelled, so nothing was connected. "
                "Connecting needs an administrator of your Google Workspace to "
                "sign in and allow Switch to see which organisation it is."
            )
        return super().describe_callback_error(error=error, description=description)

    # ── The webhook half the ABC declares and Google Chat does not have ──────
    #
    # The shared app's events arrive over Cloud Pub/Sub. `webhook_endpoints`
    # is empty, so no request to `/messaging/google_chat/*` reaches these: the
    # route answers 404 before anything is read, and `disconnect` skips
    # `revoke` for a tokenless install. They raise loudly, being reachable
    # only from code that wired a Google Chat webhook up by mistake.

    async def revoke(self, *, bot_token: str) -> None:
        raise NotImplementedError(
            "a Google Chat install has no per-install token to revoke; the "
            "shared app's service account is deployment config"
        )

    async def verify_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> None:
        raise MessagingInstallError(_NO_WEBHOOK)

    def parse_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> list[InboundWebhook]:
        raise NotImplementedError(_NO_WEBHOOK)

    def workspace_of_event(self, payload: Mapping[str, object]) -> str:
        raise NotImplementedError(_NO_WEBHOOK)

    def revocation_of_event(self, payload: Mapping[str, object]) -> str | None:
        raise NotImplementedError(_NO_WEBHOOK)


def _json_object(response: httpx.Response) -> dict[str, Any]:
    """The JSON object a response carries, or an empty one when it carries
    anything else."""
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _error_name(payload: Mapping[str, Any]) -> str:
    """Google's own short name for an error, never the response body, which
    can echo what was sent."""
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("status") or error.get("code")
    if isinstance(error, (str, int)) and len(str(error)) <= 64:
        return str(error)
    return "no reason given"
