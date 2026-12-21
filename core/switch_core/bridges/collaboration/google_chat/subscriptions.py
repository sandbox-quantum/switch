from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from switch_core.bridges.collaboration.google_chat.client import (
    WORKSPACE_EVENT_TYPES,
    GoogleChatClient,
)

logger = logging.getLogger(__name__)

# Default renewal threshold: renew if expiring in less than 30 minutes (1800s)
RENEWAL_THRESHOLD_SECONDS = 1800
# Default Workspace Events subscription TTL: 4 hours (14400s)
SUBSCRIPTION_TTL_SECONDS = 14400


@dataclass
class WorkspaceEventsSubscription:
    space_name: str
    subscription_name: str
    expires_at: float


class WorkspaceEventsManager:
    """Manages Google Workspace Events subscriptions for spaces and their proactive renewal."""

    def __init__(
        self,
        client: GoogleChatClient,
        pubsub_topic: str | None,
        *,
        has_user_oauth: bool,
    ) -> None:
        self._client = client
        self._pubsub_topic = pubsub_topic
        self._has_user_oauth = has_user_oauth
        self._subscriptions: dict[str, WorkspaceEventsSubscription] = {}
        # Spaces whose subscription Google refused, or that another
        # subscription this connection cannot use already reads, and why. A
        # space here hears only what Chat hands the app itself: mentions of
        # it, commands and card presses.
        self._failures: dict[str, str] = {}
        self._renewal_task: asyncio.Task[None] | None = None
        self._running = False

    def set_topic(self, pubsub_topic: str | None) -> None:
        """Name the Pub/Sub topic subscriptions deliver to, for a bridge on
        the shared Google Chat app, which learns the topic when the shared
        app is attached and not from its own settings."""
        self._pubsub_topic = pubsub_topic

    @property
    def active_subscriptions(self) -> dict[str, WorkspaceEventsSubscription]:
        return dict(self._subscriptions)

    @property
    def enabled(self) -> bool:
        """Whether this connection is set up to read whole spaces at all."""
        return bool(self._has_user_oauth and self._pubsub_topic)

    @property
    def failures(self) -> dict[str, str]:
        return dict(self._failures)

    def reads_whole_space(self, space_name: str) -> bool:
        """Whether every message in `space_name` reaches Switch, not only the
        ones Chat hands the app."""
        return self.enabled and space_name not in self._failures

    def forget_space(self, space_name: str) -> None:
        """Stop renewing a space's subscription: the space is gone, and
        Google drops the subscription with it."""
        self._subscriptions.pop(space_name, None)
        self._failures.pop(space_name, None)

    def _unusable(self, sub: dict[str, object]) -> str | None:
        """Why an existing subscription cannot stand in for this connection's
        own, or None when it can: it delivers to this connection's topic and
        Google has it active."""
        endpoint = sub.get("notificationEndpoint")
        topic = endpoint.get("pubsubTopic") if isinstance(endpoint, dict) else None
        name = sub.get("name")
        if topic != self._pubsub_topic:
            return (
                f"Workspace Events subscription {name} delivers to Pub/Sub "
                f"topic {topic}, not this connection's {self._pubsub_topic}."
            )
        state = sub.get("state")
        if state != "ACTIVE":
            reason = sub.get("suspensionReason")
            return (
                f"Workspace Events subscription {name} is {state or 'in no known state'}"
                + (f" ({reason})" if reason else "")
                + ", so it delivers nothing."
            )
        return None

    async def _adopt(self, space_name: str, sub: dict[str, object]) -> float:
        """Take over this connection's own subscription for `space_name`,
        and return when it expires. The caller has checked it with
        `_unusable`.

        One made when the bridge asked for fewer kinds of event is asked for
        the rest. If Google declines, the subscription is still used: it
        delivers the messages it always did.
        """
        sub_name = str(sub.get("name") or "")
        expires_at = self._parse_expire_time(cast("str | None", sub.get("expireTime")))
        self._subscriptions[space_name] = WorkspaceEventsSubscription(
            space_name=space_name,
            subscription_name=sub_name,
            expires_at=expires_at,
        )
        self._failures.pop(space_name, None)
        asked_for = sub.get("eventTypes")
        if isinstance(asked_for, list) and not set(WORKSPACE_EVENT_TYPES) <= set(
            asked_for
        ):
            try:
                await self._client.patch_workspace_events_subscription_event_types(
                    sub_name
                )
            except Exception as exc:
                logger.warning(
                    "Workspace Events subscription %s for %s does not deliver "
                    "edits, deletions and people leaving, and Google would not "
                    "change it: %s",
                    sub_name,
                    space_name,
                    exc,
                )
        return expires_at

    def start(self) -> None:
        """Start the proactive renewal loop on the lease-holding pod."""
        if not self._has_user_oauth or not self._pubsub_topic:
            logger.info(
                "Workspace Events subscriptions disabled: requires user OAuth credentials "
                "and pubsub_topic in connection config."
            )
            return

        self._running = True
        self._renewal_task = asyncio.create_task(
            self._renewal_loop(),
            name="google-chat-workspace-events-renewal",
        )

    async def stop(self) -> None:
        """Stop the proactive renewal loop."""
        self._running = False
        if self._renewal_task:
            self._renewal_task.cancel()
            try:
                await self._renewal_task
            except asyncio.CancelledError:
                pass
            self._renewal_task = None

    def _parse_expire_time(self, expire_str: str | None) -> float:
        if not expire_str:
            return time.time() + SUBSCRIPTION_TTL_SECONDS
        try:
            # Handles RFC3339 timestamps like 2026-11-02T15:00:00.000Z
            dt = datetime.fromisoformat(expire_str.replace("Z", "+00:00"))
            return dt.timestamp()
        except Exception:
            return time.time() + SUBSCRIPTION_TTL_SECONDS

    async def ensure_space_subscription(self, space_name: str) -> None:
        """Ensure an active Workspace Events subscription exists for `space_name`."""
        if not self._has_user_oauth or not self._pubsub_topic:
            logger.debug(
                "Skipping Workspace Events subscription for %s (no User OAuth or topic configured).",
                space_name,
            )
            return

        now = time.time()
        existing = self._subscriptions.get(space_name)
        if existing and existing.expires_at > now + RENEWAL_THRESHOLD_SECONDS:
            return

        try:
            res = await self._client.create_workspace_events_subscription(
                space_name,
                self._pubsub_topic,
                include_resource=True,
            )
            sub_name = res.get("name", "")
            expire_time_str = res.get("expireTime")
            expires_at = self._parse_expire_time(expire_time_str)

            self._subscriptions[space_name] = WorkspaceEventsSubscription(
                space_name=space_name,
                subscription_name=sub_name,
                expires_at=expires_at,
            )
            self._failures.pop(space_name, None)
            logger.info(
                "Created Workspace Events subscription for %s: %s (expires in %ds)",
                space_name,
                sub_name,
                int(expires_at - now),
            )
        except Exception as exc:
            err_str = str(exc)
            if "409" in err_str or "ALREADY_EXISTS" in err_str:
                logger.info(
                    "Workspace Events subscription for %s already exists, adopting...",
                    space_name,
                )
                try:
                    norm_space = self._client._normalize_space_name(space_name)
                    target_res = f"//chat.googleapis.com/{norm_space}"
                    subs = await self._client.list_workspace_events_subscriptions(
                        target_resource=target_res
                    )
                    for sub in subs:
                        if self._unusable(sub) is None:
                            await self._adopt(space_name, sub)
                            return
                    if subs:
                        err_str = (
                            "A subscription for this space already exists and "
                            "this connection cannot use it. "
                            f"{self._unusable(subs[0])}"
                        )
                except Exception as adopt_exc:
                    logger.warning(
                        "Failed to adopt existing subscription for %s: %s",
                        space_name,
                        adopt_exc,
                    )
            self._failures[space_name] = err_str
            logger.warning(
                "Failed to create Workspace Events subscription for %s, so only "
                "messages that mention the app arrive from it: %s",
                space_name,
                err_str,
            )

    async def reconcile_subscriptions(self) -> None:
        """Discover existing subscriptions and ensure subscriptions exist for all joined spaces.

        Called on startup by the lease-holding pod so that after pod failover or rolling deploy,
        the incoming owner re-attaches to existing Workspace Events subscriptions without dropouts.
        """
        if not self._has_user_oauth or not self._pubsub_topic:
            return

        now = time.time()

        # 1. Adopt active subscriptions already registered in Google Workspace Events API
        try:
            existing_subs = await self._client.list_workspace_events_subscriptions()
            for sub in existing_subs:
                sub_name = sub.get("name", "")
                target_resource = sub.get("targetResource", "")
                expires_at = self._parse_expire_time(sub.get("expireTime"))
                if target_resource and "spaces/" in target_resource:
                    space_name = "spaces/" + target_resource.split("spaces/")[-1]
                    unusable = self._unusable(sub)
                    if unusable is not None:
                        logger.warning(
                            "Not adopting a subscription for %s: %s",
                            space_name,
                            unusable,
                        )
                    elif expires_at > now:
                        await self._adopt(space_name, sub)
                        logger.info(
                            "Adopted existing Workspace Events subscription for %s: %s (expires in %ds)",
                            space_name,
                            sub_name,
                            int(expires_at - now),
                        )
        except Exception as exc:
            logger.warning(
                "Could not list existing Workspace Events subscriptions, so "
                "none is adopted and each space is subscribed afresh: %s",
                exc,
            )

        # 2. List spaces the bot is in and ensure an active subscription for each
        try:
            spaces = await self._client.list_spaces()
            for space in spaces:
                space_name = space.get("name")
                if space_name:
                    await self.ensure_space_subscription(space_name)
        except Exception as exc:
            logger.warning("Could not list spaces to reconcile subscriptions: %s", exc)

    async def renew_expiring_subscriptions(self) -> None:
        """Renew any active subscription nearing expiration."""
        now = time.time()
        for space_name, sub in list(self._subscriptions.items()):
            if sub.expires_at - now < RENEWAL_THRESHOLD_SECONDS:
                try:
                    res = await self._client.patch_workspace_events_subscription_ttl(
                        sub.subscription_name,
                        ttl_seconds=SUBSCRIPTION_TTL_SECONDS,
                    )
                    expire_time_str = res.get("expireTime")
                    sub.expires_at = self._parse_expire_time(expire_time_str)
                    logger.info(
                        "Proactively renewed Workspace Events subscription %s for %s",
                        sub.subscription_name,
                        space_name,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to renew Workspace Events subscription %s: %s",
                        sub.subscription_name,
                        exc,
                    )

    async def _renewal_loop(self) -> None:
        """Periodic background renewal loop."""
        # Initial reconciliation across active spaces and subscriptions on start
        try:
            await self.reconcile_subscriptions()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error(
                "Error in initial Workspace Events subscription reconciliation: %s",
                exc,
            )

        while self._running:
            try:
                await self.renew_expiring_subscriptions()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Error in Workspace Events renewal loop: %s", exc)

            try:
                # Check every 10 minutes (600 seconds)
                await asyncio.sleep(600)
            except asyncio.CancelledError:
                break
