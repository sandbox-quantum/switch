"""A room's item as the gateway shows it, on its routes and its chat stream."""

from __future__ import annotations

from typing import Any

from switch_core.chats.views import CamelModel
from switch_core.db.models import App, RoomItem


class ItemAppView(CamelModel):
    slug: str
    name: str
    # Where people's browsers reach the store: its own address, or, for a
    # app whose items Switch keeps (`kept`), the kept store on the apps
    # address.
    base_url: str | None
    kept: bool


class RoomItemView(CamelModel):
    item_id: str
    room_id: str
    app: ItemAppView
    type: str
    ref: str
    title: str
    summary: dict[str, Any]
    revision: int
    updated_at: str

    @classmethod
    def of(cls, item: RoomItem, app: App) -> RoomItemView:
        return cls(
            item_id=item.id,
            room_id=item.room_id,
            app=ItemAppView(
                slug=app.slug,
                name=app.name,
                base_url=app.base_url,
                kept=app.kept,
            ),
            type=item.type,
            ref=item.ref,
            title=item.title,
            summary=item.summary,
            revision=item.revision,
            updated_at=item.updated_at.isoformat(),
        )
