"""Who sees which of an agent's activity rows, and in how much detail.

One filter, `shown_rows`, decides it for every place the rows leave Switch:
the web chat's activity snapshot (`GET /chats/{room}/activity`), its live
stream (`/chats/activity/events`) and the turns drawn on messaging apps
(`session_activity/publisher.py`). Sharing it is the point: the snapshot and
the stream cannot disagree about a row, and a reader never gets on one path
what the other withholds.

The rules:

1. A row naming another room (`target_room_id`, the room a Switch tool call
   was given, set and not the row's own room) shows only to a viewer who is
   a member of that room. For anyone else a post there is left out, and any
   other call there (a `read_context`, a `get_room_detail`) is blanked: what
   it returned is that room's. A failed cross-room call to a room the agent
   is not in (`target_room_id` empty) names no room anyone is in, so it is
   withheld from everyone. A messaging app's channel is read by everyone in
   it at once, so no one there counts as a member of another room.
2. Only the room's managers (its owner, its room admins and the operator)
   are sent the agent's own text: it is never drawn in web chat, routinely
   says what the agent read or posted elsewhere, and may be written before
   the post it speaks of, when nothing yet says which turn will cross rooms.
   A manager still loses it in a turn that reached a room they are not in.
3. A Switch tool call that names no room is blanked for everyone but the
   managers when nothing says which room its output came from: a tool that
   reads across rooms (`list_rooms`, `list_agents`), a Switch tool not known
   here, or a room the agent is not in. A tool that acts on the session's own
   room when given none (`OWN_ROOM_SWITCH_TOOLS`) is that room's: a host
   records the room for it, and one that predates recording it is read as
   having called it in its own room.
4. A room set to `agent_activity: status` shows people who do not manage it
   only that its agents are working: each tool call becomes a blank
   "Working…" step, the host's notices are left out, and the turn keeps its
   state with its words blanked. People's own messages in the turn are
   theirs and the room's, and stay.

The setting lives in the room's metadata under `AGENT_ACTIVITY_KEY`, so it
needs no migration; anything but "status" there reads as "all".
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

#: The room metadata key holding the room's activity setting.
AGENT_ACTIVITY_KEY = "agent_activity"
AgentActivity = Literal["all", "status"]
AGENT_ACTIVITY_ALL: Final = "all"
AGENT_ACTIVITY_STATUS: Final = "status"

#: What a blanked tool call is titled for a viewer of a `status` room.
WORKING_TITLE = "Working…"

# The rows a `status` room keeps for a viewer who does not manage it: the
# turn itself, and the people's messages in it. Tool calls stay, blanked;
# every other kind (the agent's own text, the host's notices) is dropped.
_TURN_KIND = "turn"
_KEPT_AS_IS = frozenset({"user-message"})
_BLANKED = frozenset({"tool-activity"})
# The agent's own words in a turn, for managers alone (rule 2).
_AGENT_TEXT = frozenset({"assistant-message"})
# A Switch tool as each provider titles it, as `switchTool` in the
# switch-client reads it: `mcp__switch__read_context`, `mcp_switch_…`,
# `mcp__editor_switch_<tag>__…`, `switch.…` and `switch_…`.
_SWITCH_TOOL = re.compile(
    r"^(?:Run\s+)?(?:mcp__switch__|mcp_switch_|mcp__editor_switch_[^_\s]+__|switch[._])"
    r"(\w+)(?:[\s:]|$)"
)
# The Switch tools that act on the session's own room when the agent passes
# no `room_id`. Mirrored in the session host's
# `agent-providers/src/session-v1/switch-room-tools.ts`, which records that
# room on the row; `properties/test_activity_visibility.py` fails if the two
# lists differ.
OWN_ROOM_SWITCH_TOOLS = frozenset(
    {
        "add_room_item",
        "assume_role",
        "create_room_document",
        "define_role",
        "delete_role",
        "delete_room_document",
        "download_attachment",
        "edit_role",
        "list_participants",
        "list_references",
        "list_roles",
        "list_room_items",
        "load_internal_documents",
        "post_message",
        "read_context",
        "release_role",
        "request_secret",
        "send_attachment",
        "send_targeted_message",
        "set_agent_room_settings",
        "update_room_document",
    }
)
# The Switch tools that post: one naming a room the viewer is not in is left
# out rather than blanked, as its line would say where it posted.
_POST_TOOLS = frozenset({"post_message", "send_targeted_message", "send_attachment"})


def agent_activity_in(metadata: Mapping[str, Any] | None) -> AgentActivity:
    """The room's activity setting, from its metadata: "all" unless set to "status"."""
    value = (metadata or {}).get(AGENT_ACTIVITY_KEY)
    return (
        AGENT_ACTIVITY_STATUS if value == AGENT_ACTIVITY_STATUS else AGENT_ACTIVITY_ALL
    )


def check_agent_activity(value: str) -> AgentActivity:
    """`value` as a setting, or ValueError naming the ones there are."""
    if value == AGENT_ACTIVITY_ALL:
        return AGENT_ACTIVITY_ALL
    if value == AGENT_ACTIVITY_STATUS:
        return AGENT_ACTIVITY_STATUS
    raise ValueError(
        f"agent_activity must be {AGENT_ACTIVITY_ALL!r} or "
        f"{AGENT_ACTIVITY_STATUS!r}, not {value!r}."
    )


class ActivityRow(Protocol):
    """What the filter reads of a row (`AgentSessionActivityItem`)."""

    @property
    def agent_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def tool(self) -> str | None: ...

    @property
    def room_id(self) -> str | None: ...

    @property
    def target_room_id(self) -> str | None: ...


def switch_tool(row: ActivityRow) -> str | None:
    """The Switch tool a tool row called (`read_context`), or None for any
    other row."""
    if row.kind != "tool-activity":
        return None
    for name in (row.tool, row.title):
        if name and (match := _SWITCH_TOOL.match(name)):
            return match.group(1)
    return None


def other_room_target(row: ActivityRow) -> str | None:
    """The other room a row's call names, or None for a row naming its own
    room or none. An empty string is a failed call to a room the agent is
    not in."""
    target = row.target_room_id
    if target is None or target == row.room_id:
        return None
    return target


def other_room_targets(rows: Iterable[ActivityRow]) -> set[str]:
    """The other rooms `rows` name, to ask which of them a viewer is in."""
    return {target for row in rows if (target := other_room_target(row)) is not None}


def shown_by_its_turn(row: ActivityRow) -> bool:
    """Whether a viewer may see `row` only once its whole turn is known: the
    agent's text, which a call elsewhere in the same turn withholds."""
    return row.kind in _AGENT_TEXT


def _turn_of(row: ActivityRow) -> tuple[str, str, str]:
    return (row.agent_id, row.session_id, row.turn_id)


@dataclass(frozen=True)
class ActivityViewer:
    """Who is reading one room's activity, as far as the filter cares.

    `manager`: the viewer manages the room (its owner, a room admin or the
    operator); never a messaging app's channel. `full_detail`: the room
    shows every step (set to "all", or the viewer manages it). `member_of`:
    the other rooms the viewer is a member of, among those the rows name;
    empty for a messaging app's channel.
    """

    manager: bool
    full_detail: bool
    member_of: frozenset[str]


def platform_viewer(metadata: Mapping[str, Any] | None) -> ActivityViewer:
    """A messaging app's channel, read by everyone in it alike: nobody's
    other rooms count, and a `status` room is status for all of them."""
    return ActivityViewer(
        manager=False,
        full_detail=agent_activity_in(metadata) == AGENT_ACTIVITY_ALL,
        member_of=frozenset(),
    )


@dataclass(frozen=True)
class ShownRow[T]:
    """A row a viewer may see; `blanked` when only that it happened may show."""

    row: T
    blanked: bool


def shown_rows[R: ActivityRow](
    rows: Iterable[R], viewer: ActivityViewer
) -> list[ShownRow[R]]:
    """The rows `viewer` may see, in order, each marked when it must be blanked.

    Whether the agent's text in a turn may show depends on the turn's other
    rows, so `rows` holds whole turns: a caller after one row filters its
    turn and picks the row out.

    The rows themselves are never changed (they are a session's ORM rows);
    whoever turns a row into what the viewer receives blanks a marked one.
    """
    rows = list(rows)
    withheld = {
        _turn_of(row)
        for row in rows
        if (target := other_room_target(row)) is not None
        and target not in viewer.member_of
    }
    shown: list[ShownRow[R]] = []
    for row in rows:
        target = other_room_target(row)
        unseen_room = target is not None and target not in viewer.member_of
        tool = switch_tool(row)
        if unseen_room and (tool in _POST_TOOLS or tool is None):
            continue
        if row.kind in _AGENT_TEXT and (
            not viewer.manager or _turn_of(row) in withheld
        ):
            continue
        if not viewer.full_detail:
            if row.kind == _TURN_KIND or row.kind in _BLANKED:
                shown.append(ShownRow(row, blanked=True))
            elif row.kind in _KEPT_AS_IS:
                shown.append(ShownRow(row, blanked=False))
            continue
        unrecorded = (
            tool is not None
            and tool not in OWN_ROOM_SWITCH_TOOLS
            and row.target_room_id is None
            and not viewer.manager
        )
        shown.append(ShownRow(row, blanked=unseen_room or unrecorded))
    return shown
