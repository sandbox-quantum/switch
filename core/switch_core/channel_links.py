"""Links to a bridged room's channel on its messaging app, built by the
bridge's live adapter."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )
    from switch_core.db.models import Room

logger = logging.getLogger(__name__)


async def channel_deeplink(
    lifecycle: CollaborationBridgeLifecycleService, room: Room
) -> str | None:
    """Native deeplink to open the room's external channel in the messaging
    app. None when not bridged, the bridge isn't running, or the platform has
    no such scheme."""
    if not room.bridge_id or not room.external_channel_id:
        return None
    adapter = lifecycle.get_adapter(room.bridge_id)
    if adapter is None:
        return None
    try:
        return await adapter.channel_deeplink(room.external_channel_id)
    except Exception:
        logger.warning(
            "Failed to build channel deeplink for room %s", room.id, exc_info=True
        )
        return None


async def channel_web_url(
    lifecycle: CollaborationBridgeLifecycleService, room: Room
) -> str | None:
    """An https link to the room's channel on its app, or None.

    Only a web address: a native scheme (`slack://`, `mattermost://`) is not
    something a chat message can be trusted to open, so adapters that use one
    for `channel_deeplink` give their web address as `channel_web_url`.
    """
    if not room.bridge_id or not room.external_channel_id:
        return None
    adapter = lifecycle.get_adapter(room.bridge_id)
    if adapter is None:
        return None
    try:
        url = await adapter.channel_web_url(room.external_channel_id)
    except Exception:
        logger.warning(
            "Could not build a channel link for room %s", room.id, exc_info=True
        )
        return None
    return url if url is not None and url.startswith("https://") else None
