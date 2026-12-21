"""Pulling one Cloud Pub/Sub subscription.

Google Chat delivers a Chat app's events, and the Workspace Events it
subscribed to, into a Pub/Sub subscription that Switch pulls. A bridge on a
Chat app its own workspace registered pulls that app's subscription. The
shared Google Chat app (`shared_app.py`) pulls the one subscription every
organisation's events arrive in. Both pull the same way, which is what lives
here; what is done with a pulled message is the caller's.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from switch_core.bridges.collaboration.google_chat.client import GoogleChatClient

logger = logging.getLogger(__name__)

# Every pulled message has its deadline pushed out to this as soon as the batch
# arrives, and again every ACK_EXTENSION_INTERVAL while it waits or is handled,
# so the subscription's own ack deadline (10s by default) never decides it.
ACK_DEADLINE_EXTENSION_SECONDS = 60
ACK_EXTENSION_INTERVAL = 20
# An RFC 3339 time's fraction beyond microseconds, which `datetime` cannot read.
_BEYOND_MICROSECONDS = re.compile(r"(\.\d{6})\d+")


@dataclass(frozen=True)
class PulledEvent:
    """One Pub/Sub message's event, decoded: the JSON object it carried, the
    message's attributes, Pub/Sub's own id for the message, and when Google
    published it, or None when the message does not say."""

    payload: dict[str, Any]
    attributes: dict[str, str]
    message_id: str
    published_at: datetime | None = None


def decode_pubsub_message(message: dict[str, Any]) -> PulledEvent | None:
    """The event one pulled Pub/Sub message carries, or None when its data is
    not a JSON object, which nothing can handle and no redelivery would fix."""
    message_id = str(message.get("messageId") or "")
    try:
        raw = base64.b64decode(message.get("data", ""))
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("the data is not a JSON object")
    except Exception as exc:
        logger.warning(
            "Pub/Sub message data is not valid JSON (%s): %s", message_id, exc
        )
        return None
    attributes = message.get("attributes")
    return PulledEvent(
        payload=payload,
        attributes=attributes if isinstance(attributes, dict) else {},
        message_id=message_id,
        published_at=_publish_time(message.get("publishTime")),
    )


def _publish_time(raw: object) -> datetime | None:
    """Pub/Sub's RFC 3339 `publishTime`, which can carry nanoseconds that
    `datetime` cannot read, or None when it is absent or unreadable."""
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(
            _BEYOND_MICROSECONDS.sub(r"\1", raw).replace("Z", "+00:00")
        )
    except ValueError:
        return None


class PubSubPuller:
    """Pulls one subscription and hands each message to `handle`.

    `handle(ack_id, message)` is given every pulled message in turn and
    acknowledges the ones it is done with. A message it leaves unacknowledged
    is delivered again by Pub/Sub. While a message waits its turn or is being
    handled, its ack deadline is kept pushed out, so a slow handler does not
    cause a redelivery of its own.
    """

    def __init__(
        self,
        client: GoogleChatClient,
        project_id: str,
        subscription_id: str,
        handle: Callable[[str, dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._client = client
        self.project_id = project_id
        self.subscription_id = subscription_id
        self._handle = handle
        self._running = False
        self._pull_task: asyncio.Task[None] | None = None
        self._extender_task: asyncio.Task[None] | None = None
        self._inflight_ack_ids: set[str] = set()

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        """Start the background pull loop and ack extension."""
        self._running = True
        self._pull_task = asyncio.create_task(
            self._pull_loop(), name="google-chat-pubsub-pull"
        )
        self._extender_task = asyncio.create_task(
            self._ack_extender_loop(),
            name="google-chat-pubsub-ack-extender",
        )

    async def stop(self) -> None:
        """Stop pulling. Deliveries still being handled are left unacked."""
        self._running = False
        for name in ("_pull_task", "_extender_task"):
            task: asyncio.Task[None] | None = getattr(self, name)
            setattr(self, name, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._inflight_ack_ids.clear()

    async def acknowledge(self, ack_id: str) -> None:
        await self._client.acknowledge_pubsub_messages(
            self.project_id, self.subscription_id, [ack_id]
        )

    async def _ack_extender_loop(self) -> None:
        """Periodically extend ack deadline for in-flight slow turn messages."""
        while self._running:
            try:
                await asyncio.sleep(ACK_EXTENSION_INTERVAL)
                ack_ids = list(self._inflight_ack_ids)
                if ack_ids:
                    await self._client.modify_ack_deadline(
                        self.project_id,
                        self.subscription_id,
                        ack_ids,
                        ack_deadline_seconds=ACK_DEADLINE_EXTENSION_SECONDS,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error extending Pub/Sub ack deadlines: %s", exc)

    async def _pull_loop(self) -> None:
        """Background pull loop."""
        while self._running:
            try:
                messages = await self._client.pull_pubsub_messages(
                    self.project_id,
                    self.subscription_id,
                    max_messages=10,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error pulling messages from Pub/Sub: %s", exc)
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    break
                continue

            if not messages:
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    break
                continue

            batch = [m for m in messages if m.get("ackId")]
            batch_ack_ids = [m["ackId"] for m in batch]
            self._inflight_ack_ids.update(batch_ack_ids)
            try:
                await self._client.modify_ack_deadline(
                    self.project_id,
                    self.subscription_id,
                    batch_ack_ids,
                    ack_deadline_seconds=ACK_DEADLINE_EXTENSION_SECONDS,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(
                    "Could not extend the ack deadline of a pulled batch; some "
                    "messages may be redelivered: %s",
                    exc,
                )

            for msg_item in batch:
                ack_id = msg_item["ackId"]
                try:
                    await self._handle(ack_id, msg_item.get("message", {}))
                except asyncio.CancelledError:
                    # Inflight uncommitted deliveries remain unacked on shutdown/lease loss
                    raise
                except Exception as exc:
                    logger.error(
                        "Failed processing Pub/Sub message %s: %s", ack_id, exc
                    )
                finally:
                    self._inflight_ack_ids.discard(ack_id)
