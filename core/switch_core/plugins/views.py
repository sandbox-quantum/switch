"""A room's item as the gateway shows it, on its routes and its chat stream."""

from __future__ import annotations

from typing import Any

from switch_core.chats.views import CamelModel
from switch_core.db.models import Plugin, RoomItem


class ItemPluginView(CamelModel):
    slug: str
    name: str
    base_url: str


class RoomItemView(CamelModel):
    item_id: str
    room_id: str
    plugin: ItemPluginView
    type: str
    ref: str
    title: str
    summary: dict[str, Any]
    revision: int
    updated_at: str

    @classmethod
    def of(cls, item: RoomItem, plugin: Plugin) -> RoomItemView:
        return cls(
            item_id=item.id,
            room_id=item.room_id,
            plugin=ItemPluginView(
                slug=plugin.slug, name=plugin.name, base_url=plugin.base_url
            ),
            type=item.type,
            ref=item.ref,
            title=item.title,
            summary=item.summary,
            revision=item.revision,
            updated_at=item.updated_at.isoformat(),
        )
