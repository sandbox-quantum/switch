"""The one deployment-level Google Chat app.

The shared Google Chat app is the Chat app Switch registered with Google and
published, which an organisation installs from the Google Workspace
Marketplace rather than building its own. Google delivers every installing
organisation's events into the app's one Cloud Pub/Sub subscription, and the
app's one service account signs in for all of them. So, like Discord's
Gateway client, this object holds that credential, pulls that subscription,
binds no organisation, and is not a bridge.

Each organisation that connected gets an ordinary bridge, which holds no
credential and pulls nothing (`event_delivery: shared`). This hands that
bridge the app's sign-in when it starts, and then every event of its
organisation, and no other organisation's.

**Which organisation an event is for** is read from the space it happened
in, never from anything the event's sender typed. Google names the
organisation that owns a space in the space's `customer` field. A direct chat
has no `customer`, so its organisation is that of the person in it. An event
whose organisation has not connected Switch is dropped: there is no default
bridge and no first bridge.

The pull is owned work (`ownership.py`, kind `GOOGLE_CHAT_APP`): it runs in
one process, and the bridges on the shared app are held in that same process
(`GoogleChatAdapter.held_with`), because the events reach them in-process.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.google_chat.adapter import (
    GOOGLE_CHAT_APP,
    GOOGLE_CHAT_APP_KEY,
    GoogleChatAdapter,
    GoogleChatSharedConnection,
)
from switch_core.bridges.collaboration.google_chat.auth import GoogleAuthManager
from switch_core.bridges.collaboration.google_chat.client import (
    GoogleChatClient,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.google_chat.consumer import (
    chat_app_event,
    cloud_event_of,
)
from switch_core.bridges.collaboration.google_chat.formatting import space_of_message
from switch_core.bridges.collaboration.google_chat.pubsub import (
    PubSubPuller,
    PulledEvent,
    decode_pubsub_message,
)
from switch_core.bridges.collaboration.install_service import (
    MessagingInstallService,
    WebhookBridgeUnavailable,
    WebhookWorkspaceUnknown,
)
from switch_core.outbound import OutboundPolicy
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from switch_core.ownership import Fence, OwnedKind, Ownership

logger = logging.getLogger(__name__)

PLATFORM = "google_chat"

# How many spaces' organisations are remembered. The organisation that owns a
# space never changes, so an entry is never wrong, only forgotten.
_SPACES_REMEMBERED = 50_000
# How many people of a direct chat are read to find the one person in it.
_DIRECT_CHAT_MEMBERS_READ = 10
# How long after Google published an event it is left for redelivery when its
# organisation's bridge is not running, or when Google would not say which
# organisation it is for. A bridge that is restarting hears the event once it
# is back. A bridge that stays stopped does not have its events delivered
# again and again for the days Pub/Sub keeps them.
_REDELIVERY_WINDOW_SECONDS = 600.0

_CHAT_RESOURCE_PREFIX = "//chat.googleapis.com/"


def space_of_event(event: PulledEvent) -> str | None:
    """The space an event happened in, as `spaces/AAAA`, or None when the
    event names none.

    A Workspace Events CloudEvent names the space it is subscribed to as its
    subject, and failing that the message, membership or space in its data
    does. A Chat app interaction event carries the space itself.
    """
    cloud_event = cloud_event_of(event.payload, event.attributes)
    if cloud_event is None:
        space = chat_app_event(event.payload).get("space")
        name = space.get("name") if isinstance(space, dict) else None
        return name if isinstance(name, str) and name else None

    subject = event.attributes.get("ce-subject") or event.payload.get("subject")
    if isinstance(subject, str) and subject.startswith(_CHAT_RESOURCE_PREFIX):
        named = _space_in(subject.removeprefix(_CHAT_RESOURCE_PREFIX))
        if named is not None:
            return named
    _type, _id, data = cloud_event
    # A batch lists its changes under the plural; every change in one batch is
    # from the one subscription, so the first names the space of them all.
    for key in ("message", "membership", "space"):
        item = data.get(key)
        if not isinstance(item, dict):
            several = data.get(f"{key}s")
            item = several[0] if isinstance(several, list) and several else None
        if isinstance(item, dict):
            named = _space_in(str(item.get("name") or ""))
            if named is not None:
                return named
    return None


def _space_in(resource_name: str) -> str | None:
    """The `spaces/AAAA` a Chat resource name starts with: a space's own
    name, or a message's or membership's inside one."""
    parts = resource_name.split("/")
    if len(parts) >= 2 and parts[0] == "spaces" and parts[1]:
        return f"spaces/{parts[1]}"
    return space_of_message(resource_name)


def customer_of_space(space: dict[str, Any]) -> str | None:
    """The organisation that owns a space, as Google's customer id
    (`C03g7vnki`), or None when the space names none, as a direct chat does.

    Google writes it `customers/C03g7vnki`.
    """
    customer = space.get("customer")
    if not isinstance(customer, str):
        return None
    customer_id = customer.removeprefix("customers/")
    return customer_id or None


def customer_of_person(user: dict[str, Any]) -> str | None:
    """The organisation a person belongs to, as Google's customer id, or None
    for an app, or for a person Google names no organisation for (someone on
    a personal Google account).

    Google gives a person's organisation as `domainId` (`3g7vnki`), which is
    the customer id without its leading `C0`. That relation is observed (a
    space's `customer` and its members' `domainId` in the same organisation),
    not something Google documents. If it did not hold for some organisation,
    the id built here would match no connected organisation and the event
    would be dropped, never handed to another organisation's bridge.
    """
    if user.get("type") == "BOT":
        return None
    domain_id = user.get("domainId")
    if not isinstance(domain_id, str) or not domain_id:
        return None
    return f"C0{domain_id}"


class GoogleChatSharedApp:
    def __init__(
        self,
        *,
        service_account_info: dict[str, Any],
        project_id: str,
        subscription_id: str,
        topic_id: str | None,
        install_service: MessagingInstallService,
        outbound_policy: OutboundPolicy,
    ) -> None:
        self._install_service = install_service
        self._auth = GoogleAuthManager(service_account_info)
        self._auth.set_outbound_policy(outbound_policy)
        self._client = GoogleChatClient(self._auth)
        self._client.set_outbound_policy(outbound_policy)
        topic_path = topic_id
        if topic_id and "/" not in topic_id:
            topic_path = f"projects/{project_id}/topics/{topic_id}"
        self._connection = GoogleChatSharedConnection(
            auth_manager=self._auth, topic_path=topic_path
        )
        self._puller = PubSubPuller(
            self._client, project_id, subscription_id, self._route
        )
        # The organisation that owns each space, as Google said when asked.
        self._customer_of_space: OrderedDict[str, str] = OrderedDict()
        # The pull as owned work, once `own` has registered it.
        self._owned: OwnedKind | None = None

    @property
    def connection(self) -> GoogleChatSharedConnection:
        return self._connection

    def attach_if_google_chat(self, adapter: PlatformAdapter) -> None:
        """Hand a starting bridge on the shared app the app's sign-in.

        Registered as a bridge-starting listener, so it runs before the
        bridge does anything. Unconditional, like Teams' and unlike Discord's:
        there is no connection to wait for, so a bridge never starts without
        what it needs.
        """
        if isinstance(adapter, GoogleChatAdapter):
            adapter.attach_shared_app(self._connection)

    def own(self, ownership: Ownership) -> None:
        """Make the pull owned work: run in the one process that holds it,
        and by the next once that one stops or dies. Before the ownership's
        first balance, so a process that holds it at boot pulls there and
        then."""
        self._owned = ownership.kind(
            GOOGLE_CHAT_APP, start=self._take_over, stop=self._hand_over
        )
        self._owned.want(GOOGLE_CHAT_APP_KEY)

    async def _take_over(self, key: str, fence: Fence) -> None:
        """This process now holds the pull: start it."""
        logger.info("Taking over the shared Google Chat app's Pub/Sub pull")
        if not self._puller.running:
            self._puller.start()

    async def _hand_over(self, key: str) -> None:
        """This process no longer holds the pull: stop it, so it handles
        nothing more here once the next holder has started its own. What was
        being handled is left unacknowledged and is delivered to that
        holder."""
        logger.info("Handing the shared Google Chat app's Pub/Sub pull over")
        await self._puller.stop()

    async def stop(self) -> None:
        await self._puller.stop()
        await self._client.aclose()

    # ── Routing ──────────────────────────────────────────────────────────────

    async def _route(self, ack_id: str, message: dict[str, Any]) -> None:
        """Hand one pulled message to the bridge of the organisation it is
        for, and acknowledge it once it is done with.

        Runs with **no tenant bound** and resolves the organisation's bridge
        fresh for every event: this pull is every tenant's and long-lived, so
        a tenant is never kept on it. An organisation with no connection
        resolves to nothing and its event is dropped, never handed to a
        default or first bridge.
        """
        event = decode_pubsub_message(message)
        if event is None:
            # Nothing can handle it and no redelivery would fix it.
            await self._puller.acknowledge(ack_id)
            return
        space_name = space_of_event(event)
        if space_name is None:
            logger.debug("Dropping a Google Chat event that names no space")
            await self._puller.acknowledge(ack_id)
            return

        try:
            customer_id = await self._customer_of(space_name, event)
        except Exception as exc:
            # Google could not be asked right now. Whose event it is, is
            # still unknown, so it is neither handled nor thrown away.
            await self._leave_or_drop(
                ack_id,
                event,
                f"could not learn which organisation owns {space_name}: {exc}",
            )
            return
        if customer_id is None:
            logger.info(
                "Dropping a Google Chat event in %s: Google names no "
                "organisation for the space or for anyone in it",
                space_name,
            )
            await self._puller.acknowledge(ack_id)
            return

        with no_tenant():
            try:
                target = await self._install_service.resolve_by_workspace(
                    platform=PLATFORM, workspace_id=customer_id
                )
            except WebhookBridgeUnavailable as exc:
                await self._leave_or_drop(ack_id, event, str(exc))
                return
            except WebhookWorkspaceUnknown as exc:
                logger.info(
                    "Dropping a Google Chat event in %s for organisation %s: %s",
                    space_name,
                    customer_id,
                    exc,
                )
                await self._puller.acknowledge(ack_id)
                return

            adapter = target.adapter
            if not isinstance(adapter, GoogleChatAdapter) or (
                adapter.config.customer_id != customer_id
            ):
                logger.error(
                    "Bridge %s, which the install of Google Workspace "
                    "organisation %s names, is not a Google Chat bridge on the "
                    "shared app for that organisation; dropping the event",
                    target.bridge_id,
                    customer_id,
                )
                await self._puller.acknowledge(ack_id)
                return

            adapter.attach_shared_app(self._connection)
            if await adapter.consumer.handle_event(event):
                await self._puller.acknowledge(ack_id)

    async def _leave_or_drop(self, ack_id: str, event: PulledEvent, why: str) -> None:
        """Leave an event that cannot be handled right now for Pub/Sub to
        deliver again, unless it is older than the redelivery window, in
        which case acknowledge it so that it stops coming back."""
        published = event.published_at
        age = (
            (datetime.now(UTC) - published).total_seconds()
            if published is not None
            else 0.0
        )
        if age < _REDELIVERY_WINDOW_SECONDS:
            logger.info("Leaving a Google Chat event for redelivery: %s", why)
            return
        logger.warning(
            "Dropping a Google Chat event published %.0f seconds ago: %s", age, why
        )
        await self._puller.acknowledge(ack_id)

    async def _customer_of(self, space_name: str, event: PulledEvent) -> str | None:
        """The organisation the event's space belongs to, as Google's
        customer id, or None when Google names none.

        Asked of Google once for each space and remembered. A space the app
        can no longer read (it was removed, or the space was deleted) and
        that was never asked about has no answer, and its event is dropped.
        Any other failure propagates, so the event is tried again.
        """
        known = self._customer_of_space.get(space_name)
        if known is not None:
            self._customer_of_space.move_to_end(space_name)
            return known

        try:
            space = await self._client.get_space(space_name)
        except GoogleChatRefused as exc:
            if exc.status in (403, 404):
                return None
            raise
        customer_id = customer_of_space(space)
        if customer_id is None:
            customer_id = await self._customer_of_direct_chat(space_name)
        if customer_id is not None:
            self._customer_of_space[space_name] = customer_id
            while len(self._customer_of_space) > _SPACES_REMEMBERED:
                self._customer_of_space.popitem(last=False)
        return customer_id

    async def _customer_of_direct_chat(self, space_name: str) -> str | None:
        """The organisation of a space that names none: that of the people
        in it, when they all belong to one.

        A direct chat with the app has one person in it. A chat between
        several people can span organisations, and one that does belongs to
        none of them here: its events are dropped.
        """
        try:
            memberships = await self._client.list_members(
                space_name, limit=_DIRECT_CHAT_MEMBERS_READ
            )
        except GoogleChatRefused as exc:
            if exc.status in (403, 404):
                return None
            raise
        customers = {
            customer_of_person(membership.get("member") or {})
            for membership in memberships
            if (membership.get("member") or {}).get("type") != "BOT"
        }
        if len(customers) != 1:
            return None
        return customers.pop()
