"""A room made on WhatsApp is a group only the invited join, end to end
through Meta's signed webhooks.

The same genuine path as `test_whatsapp_lobby_e2e.py`: a WhatsApp connection
registered as an admin connects one, signed webhooks posted to its own address
through the real route, the real bridge lifecycle, the WhatsApp adapter and
`CollaborationCore`, down to the rows in Postgres. Only Graph is faked.

What it asserts is what a group room promises. A room made from Switch asks
WhatsApp for a group and is bound to a placeholder until WhatsApp says the
group is made, then moves onto it, and the person the room is for is sent
its invite link. A stranger holding a forwarded link is turned away; the
person invited is let in, the group is told it is connected to Switch once
someone is in it, and what they write in the group lands in the room. An
agent's reply goes to the group.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.whatsapp.adapter import PENDING_GROUP_PREFIX
from switch_core.db.models import CollaborationBridge, Message, Room
from switch_core.db.session_scope import tenant_session
from switch_core.room_service import RoomCreateConfig
from switch_core.tenant_context import tenant_scope
from tests.integration.conftest import SessionEnv
from tests.integration.test_whatsapp_lobby_e2e import (
    ADA,
    STRANGER,
    _buddy,
    _Connection,
    _eventually,
    _link_code,
    _member,
    _reply,
    whatsapp,
)
from tests.switch_core.bridges.collaboration.test_whatsapp_adapter import (
    API,
    GROUP_ID,
    PHONE_NUMBER_ID,
    graph,
    inbound,
)
from tests.switch_core.bridges.collaboration.test_whatsapp_groups import (
    LINK,
    group_event,
    made,
)

__all__ = ["graph", "whatsapp"]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.collaboration_bridges,
    pytest.mark.asyncio(loop_scope="session"),
]

GROUP = f"{API}/{GROUP_ID}"


async def _groups_allowed(wa: _Connection) -> None:
    """The bridge may make rooms, and its number has the blue tick, as the
    holder learns from Graph and keeps in the connection's config."""
    lifecycle = wa.harness.collab_lifecycle
    assert isinstance(lifecycle, CollaborationBridgeLifecycleService)
    wa.graph.on(
        "GET",
        f"{API}/{PHONE_NUMBER_ID}",
        lambda r: httpx.Response(
            200, json={"official_business_account": {"oba_status": "APPROVED"}}
        ),
    )
    await lifecycle._persist_learned_config(
        wa.bridge_id, wa.tenant_id, "groups_eligibility", "APPROVED"
    )
    factory: Any = wa.harness.session_factory
    with tenant_scope(wa.tenant_id):
        async with tenant_session(factory, wa.tenant_id) as session:
            await session.execute(
                update(CollaborationBridge)
                .where(CollaborationBridge.id == wa.bridge_id)
                .values(channel_creation_enabled=True)
            )
            await session.commit()


def _answered(wa: _Connection, method: str) -> list[dict[str, Any]]:
    return [
        json.loads(r.content)
        for r in wa.graph.requests
        if r.method == method and r.url.path == f"{GROUP}/join_requests"
    ]


async def test_a_room_made_from_switch_is_a_group_only_the_invited_join(
    whatsapp: _Connection, session_env: SessionEnv
) -> None:
    wa = whatsapp
    ada_id = await _member(wa.harness, wa.tenant_id, "ada")
    buddy_id = await _buddy(wa.harness, wa.tenant_id, ada_id, "switch-buddy-ada")
    await wa.open_chat(ADA, "wamid.welcome")
    code = await _link_code(wa, ADA, ada_id)
    await wa.say(ADA, "wamid.link", f"!link-account {code}")
    await wa.open_chat(STRANGER, "wamid.stranger")
    await _groups_allowed(wa)

    wa.graph.on(
        "POST",
        f"{API}/{PHONE_NUMBER_ID}/groups",
        lambda r: httpx.Response(
            200, json={"messaging_product": "whatsapp", "request_id": "req-1"}
        ),
    )
    wa.graph.on(
        "GET",
        f"{GROUP}/invite_link",
        lambda r: httpx.Response(200, json={"invite_link": LINK}),
    )
    wa.graph.on("GET", GROUP, lambda r: httpx.Response(200, json={"subject": "Launch"}))
    wa.graph.on(
        "POST",
        f"{GROUP}/join_requests",
        lambda r: httpx.Response(200, json={"approved_join_requests": ["jr-ada"]}),
    )
    wa.graph.on(
        "DELETE",
        f"{GROUP}/join_requests",
        lambda r: httpx.Response(200, json={"rejected_join_requests": ["jr-sam"]}),
    )

    with tenant_scope(wa.tenant_id):
        created = await wa.harness.room_service.create_room(
            RoomCreateConfig(
                name="Launch",
                description="Launch plan",
                agent_names=["switch-buddy-ada"],
                bridge_id=wa.bridge_id,
                channel_type="channel_private",
                created_by=ada_id,
                owner_id=ada_id,
            )
        )
    (room,) = [r for r in await wa.rooms() if r.id == created.room.id]
    assert room.external_channel_id == f"{PENDING_GROUP_PREFIX}req-1"
    # Nothing can be sent before the group exists.
    assert not [s for s in wa.graph.sends() if LINK in str(s)]

    await wa.post(made())

    async def moved() -> bool:
        (now,) = await wa.scoped(select(Room).where(Room.id == room.id))
        return now.external_channel_id == GROUP_ID

    await _eventually(moved, "the room to move onto the group WhatsApp made")

    async def invited() -> bool:
        return any(
            ADA.user_id in (s.get("recipient"), s.get("to"))
            or s.get("to") == ADA.phone
            for s in wa.graph.sends()
            if s.get("type") == "text" and LINK in s["text"]["body"]
        )

    await _eventually(invited, "Ada to be sent the group's invite link")

    # A stranger holding a forwarded link asks to join, and is turned away.
    await wa.post(
        group_event(
            "group_participants_update",
            {
                "type": "group_join_request_created",
                "group_id": GROUP_ID,
                "join_request_id": "jr-sam",
                "user_id": STRANGER.user_id,
            },
        )
    )

    async def stranger_rejected() -> bool:
        return any("jr-sam" in a["join_requests"] for a in _answered(wa, "DELETE"))

    await _eventually(stranger_rejected, "the stranger's request to be rejected")

    # Ada asks, and is let in.
    await wa.post(
        group_event(
            "group_participants_update",
            {
                "type": "group_join_request_created",
                "group_id": GROUP_ID,
                "join_request_id": "jr-ada",
                "user_id": ADA.user_id,
            },
        )
    )

    async def ada_approved() -> bool:
        return any("jr-ada" in a["join_requests"] for a in _answered(wa, "POST"))

    await _eventually(ada_approved, "Ada's request to be approved")
    assert not any("jr-sam" in a["join_requests"] for a in _answered(wa, "POST"))

    await wa.post(
        group_event(
            "group_participants_update",
            {
                "type": "group_participants_add",
                "group_id": GROUP_ID,
                "reason": "invite_link",
                "added_participants": [{"user_id": ADA.user_id}],
            },
        )
    )

    # Now someone is in it, the group is told it is connected to Switch.
    async def told_connected() -> bool:
        return any(
            s.get("to") == GROUP_ID
            and "connected to Switch" in s.get("text", {}).get("body", "")
            for s in wa.graph.sends()
        )

    await _eventually(told_connected, "the group to be told it is connected")

    # What she writes in the group lands in the room.
    await wa.deliver(
        "wamid.g1",
        inbound(
            {
                "id": "wamid.g1",
                "type": "text",
                "text": {"body": "hello group"},
                "group_id": GROUP_ID,
            },
            sender=ADA.phone,
            user_id=ADA.user_id,
            name=ADA.name,
        ),
    )

    async def in_the_room() -> bool:
        bodies = await wa.scoped(select(Message.body).where(Message.room_id == room.id))
        return "hello group" in bodies

    await _eventually(in_the_room, "her group message to land in the room")

    # And an agent's reply goes to the group.
    await wa.harness.client_lifecycle.start_all()

    async def running() -> bool:
        return (
            wa.harness.client_lifecycle.get_tenant_agent(buddy_id, wa.tenant_id)
            is not None
        )

    await _eventually(running, "the buddy's client to start")
    await _reply(wa, buddy_id, room, "hello Ada")

    async def replied() -> bool:
        return any(
            s.get("recipient_type") == "group"
            and s.get("to") == GROUP_ID
            and "hello Ada" in s.get("text", {}).get("body", "")
            for s in wa.graph.sends()
        )

    await _eventually(replied, "the buddy's reply to reach the group")
