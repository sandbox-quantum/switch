"""Who an approval request tags: only an account its approver confirmed is
theirs, so a claim never confirmed (possibly someone else's account) is not
notified of their requests; and, in a room on no messaging app, the approver
by name when they are in the room, recorded as a mention of them."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.approver_mention import approver_in
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.db.models import Client, ClientRoom, ExternalUserClaim, Room
from switch_core.delivery.addressing import MENTIONS_KEY, addressable_text
from tests.switch_core.test_room_service_take_over import _bridge, _person, _user

pytestmark = pytest.mark.asyncio


async def test_a_confirmed_account_is_tagged_and_an_unconfirmed_one_is_not(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge = await _bridge(session)
        confirmed_owner = await _user(session, "confirmed")
        unconfirmed_owner = await _user(session, "unconfirmed")
        theirs = await _person(
            session, bridge_id=bridge.id, platform_id="U-THEIRS", name="theirs"
        )
        someone_else = await _person(
            session, bridge_id=bridge.id, platform_id="U-OTHER", name="aaa-other"
        )
        session.add_all(
            [
                ExternalUserClaim(
                    external_user_id=theirs.id,
                    user_id=confirmed_owner,
                    verified_at=datetime.now(UTC),
                ),
                # Sorts first by name, but never confirmed: must not be tagged.
                ExternalUserClaim(
                    external_user_id=someone_else.id,
                    user_id=confirmed_owner,
                    verified_at=None,
                ),
                ExternalUserClaim(
                    external_user_id=someone_else.id,
                    user_id=unconfirmed_owner,
                    verified_at=None,
                ),
            ]
        )
        await session.commit()

        room = Room(
            transport_room_id="!bridged:test",
            name="bridged",
            description="",
            bridge_id=bridge.id,
        )
        session.add(room)
        await session.commit()

        confirmed = await approver_in(
            session, confirmed_owner, "Confirmed", bridge.id, room_id=room.id
        )
        unconfirmed = await approver_in(
            session, unconfirmed_owner, "Unconfirmed", bridge.id, room_id=room.id
        )

    assert confirmed.tagged == "@theirs"
    assert unconfirmed.tagged == "Unconfirmed"
    assert unconfirmed.content("Only Unconfirmed can approve") == {}


async def test_in_a_room_on_no_platform_a_member_is_tagged_and_recorded_as_mentioned(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        member = await _user(session, "Ada Lovelace")
        outsider = await _user(session, "Ben")
        room = Room(transport_room_id="!web:test", name="web", description="")
        session.add(room)
        client = Client(
            transport_user_id="@ada-member:test",
            display_name="Ada Lovelace",
            type=MEMBER_CLIENT_TYPE,
            user_id=member,
        )
        session.add(client)
        await session.flush()
        session.add(ClientRoom(client_id=client.id, room_id=room.id))
        await session.commit()

        tagged = await approver_in(
            session, member, "Ada Lovelace", None, room_id=room.id
        )
        named = await approver_in(session, outsider, "Ben", None, room_id=room.id)

    # An agent's text quoting the name comes first; Switch's own tag is last.
    body = "🛠️ asks: `@Ada Lovelace` …\n\nOnly @Ada Lovelace can approve"
    assert tagged.tagged == "@Ada Lovelace"
    mentions = tagged.content(body)[MENTIONS_KEY]
    assert mentions["user_ids"] == [member]
    assert mentions["person_names"] == ["Ada Lovelace"]
    [span] = mentions["spans"]
    at = body.rindex("@Ada Lovelace")
    # Offsets count UTF-16 code units, as a Switch chat's own send does: the
    # emoji before it is two of them.
    assert span == {
        "kind": "user",
        "id": member,
        "offset": len(body[:at].encode("utf-16-le")) // 2,
        "length": len("@Ada Lovelace"),
    }
    assert span["offset"] > at
    # No agent sharing the name takes it as addressed to it.
    assert "@Ada Lovelace" not in addressable_text(body, tagged.content(body))
    assert named.tagged == "Ben"
    assert named.content("Only Ben can approve") == {}
