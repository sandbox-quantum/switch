"""What a viewer is sent of a room's activity rows (`chats.activity-visibility`).

`shown_rows` is the one filter behind the web chat's activity snapshot, its
live stream and the turns drawn on messaging apps, so a claim about it holds on
every path. Pure, so it runs many more examples than a machine; the paths
themselves are pinned on Postgres in `gateway/test_chats_activity_delivery.py`
and `session_activity/test_publisher.py`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from switch_core.session_activity.visibility import (
    OWN_ROOM_SWITCH_TOOLS,
    ActivityViewer,
    other_room_target,
    shown_rows,
    switch_tool,
)

ROOM = "room-own"
ROOMS = [ROOM, "room-a", "room-b", ""]
KINDS = ["turn", "user-message", "assistant-message", "tool-activity", "notice"]
TITLES = [
    "Bash ls",
    "mcp__switch__post_message",
    "mcp__switch__read_context",
    "switch.list_rooms",
    "mcp__switch__some_new_tool",
]


@dataclass(frozen=True)
class _Row:
    index: int
    turn_id: str
    kind: str
    title: str
    room_id: str | None
    target_room_id: str | None
    tool: str | None = None
    agent_id: str = "agent"
    session_id: str = "session"


def _many() -> settings:
    current = settings()
    return settings(current, max_examples=current.max_examples * 20)


_rows = st.lists(
    st.tuples(
        st.sampled_from(["t1", "t2", "t3"]),
        st.sampled_from(KINDS),
        st.sampled_from(TITLES),
        st.none() | st.sampled_from(ROOMS),
    ),
    max_size=12,
).map(
    lambda specs: [
        _Row(index, turn, kind, title, ROOM, target)
        for index, (turn, kind, title, target) in enumerate(specs)
    ]
)


@st.composite
def _viewers(draw: st.DrawFn) -> ActivityViewer:
    manager = draw(st.booleans())
    return ActivityViewer(
        manager=manager,
        full_detail=manager or draw(st.booleans()),
        member_of=draw(st.frozensets(st.sampled_from(ROOMS[1:]))),
    )


@pytest.mark.property("chats.activity-visibility")
@_many()
@given(rows=_rows, viewer=_viewers())
def test_a_viewer_sees_another_room_only_as_its_member_and_detail_only_as_allowed(
    rows: list[_Row], viewer: ActivityViewer
) -> None:
    shown = shown_rows(rows, viewer)
    indices = [each.row.index for each in shown]
    assert indices == sorted(indices), "the rows keep their order"

    def unseen(row: _Row) -> bool:
        target = other_room_target(row)
        return target is not None and target not in viewer.member_of

    crossed = {row.turn_id for row in rows if unseen(row)}
    for each in shown:
        row, tool = each.row, switch_tool(each.row)
        if unseen(row):
            assert tool is not None and tool != "post_message", "no post elsewhere"
            assert each.blanked, "nothing read in a room the viewer is not in"
        if row.kind == "assistant-message":
            assert viewer.manager and row.turn_id not in crossed
        if (
            not viewer.manager
            and tool is not None
            and tool not in OWN_ROOM_SWITCH_TOOLS
            and row.target_room_id is None
        ):
            assert each.blanked, "a cross-room or unknown Switch call is blank"
        if (
            viewer.full_detail
            and tool in OWN_ROOM_SWITCH_TOOLS
            and other_room_target(row) is None
        ):
            assert not each.blanked, "an in-room call shows in full"
        if not viewer.full_detail:
            assert row.kind in ("turn", "user-message", "tool-activity")
            assert each.blanked == (row.kind != "user-message")

    if viewer.manager:
        kept = [
            row
            for row in rows
            if not (unseen(row) and switch_tool(row) in (None, "post_message"))
            and not (row.kind == "assistant-message" and row.turn_id in crossed)
        ]
        assert [each.row for each in shown] == kept, "a manager loses nothing else"
        assert all(each.blanked == unseen(each.row) for each in shown)


HOST_TOOLS = (
    Path(__file__).resolve().parents[4]
    / "console/packages/agent-providers/src/session-v1/switch-room-tools.ts"
)


@pytest.mark.property("chats.activity-visibility")
def test_the_host_and_switch_agree_on_which_tools_act_on_their_own_room() -> None:
    """The session host records the session's room for these tools and Switch
    reads a row of one with no room as in-room: one list, kept twice."""
    source = HOST_TOOLS.read_text()
    block = re.search(
        r"OWN_ROOM_SWITCH_TOOLS: readonly string\[\] = \[(.*?)\];", source, re.S
    )
    assert block is not None, f"no OWN_ROOM_SWITCH_TOOLS list in {HOST_TOOLS}"
    assert set(re.findall(r"'(\w+)'", block.group(1))) == OWN_ROOM_SWITCH_TOOLS
    # Tools that read across rooms are never read as in-room.
    assert not {"list_rooms", "list_all_rooms", "list_agents"} & OWN_ROOM_SWITCH_TOOLS
