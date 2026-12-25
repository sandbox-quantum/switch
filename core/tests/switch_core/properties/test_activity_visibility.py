"""What a viewer is sent of a room's activity rows (`chats.activity-visibility`).

`shown_rows` is the one filter behind the web chat's activity snapshot, its
live stream and the turns drawn on messaging apps, so a claim about it holds on
every path. Pure, so it runs many more examples than a machine; the paths
themselves are pinned on Postgres in `gateway/test_chats_activity_delivery.py`
and `session_activity/test_publisher.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from switch_core.session_activity.visibility import (
    ActivityViewer,
    other_room_target,
    shown_rows,
)

ROOM = "room-own"
ROOMS = [ROOM, "room-a", "room-b", ""]
KINDS = ["turn", "user-message", "assistant-message", "tool-activity", "notice"]


@dataclass(frozen=True)
class _Row:
    index: int
    turn_id: str
    kind: str
    room_id: str | None
    target_room_id: str | None
    agent_id: str = "agent"
    session_id: str = "session"


def _many() -> settings:
    current = settings()
    return settings(current, max_examples=current.max_examples * 20)


_rows = st.lists(
    st.tuples(
        st.sampled_from(["t1", "t2", "t3"]),
        st.sampled_from(KINDS),
        st.none() | st.sampled_from(ROOMS),
    ),
    max_size=12,
).map(
    lambda specs: [
        _Row(index, turn, kind, ROOM, target)
        for index, (turn, kind, target) in enumerate(specs)
    ]
)
_viewers = st.builds(
    ActivityViewer,
    full_detail=st.booleans(),
    member_of=st.frozensets(st.sampled_from(ROOMS[1:])),
)


@pytest.mark.property("chats.activity-visibility")
@_many()
@given(rows=_rows, viewer=_viewers)
def test_a_viewer_sees_another_room_only_as_its_member_and_detail_only_as_allowed(
    rows: list[_Row], viewer: ActivityViewer
) -> None:
    shown = shown_rows(rows, viewer)
    indices = [each.row.index for each in shown]
    assert indices == sorted(indices), "the rows keep their order"

    unseen = {
        row.turn_id
        for row in rows
        if (target := other_room_target(row)) is not None
        and target not in viewer.member_of
    }
    for each in shown:
        target = other_room_target(each.row)
        assert target is None or target in viewer.member_of
        assert not (
            each.row.kind == "assistant-message" and each.row.turn_id in unseen
        ), "the agent's text goes with its post in a room the viewer is not in"
        if viewer.full_detail:
            assert not each.blanked
        else:
            assert each.row.kind in ("turn", "user-message", "tool-activity")
            assert each.blanked == (each.row.kind != "user-message")

    allowed = [
        row
        for row in rows
        if (
            other_room_target(row) is None or other_room_target(row) in viewer.member_of
        )
        and not (row.kind == "assistant-message" and row.turn_id in unseen)
        and (
            viewer.full_detail or row.kind in ("turn", "user-message", "tool-activity")
        )
    ]
    assert [each.row for each in shown] == allowed, "nothing else is dropped"
