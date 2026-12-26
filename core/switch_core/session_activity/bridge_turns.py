"""A turn's rows as the platform renderers draw them.

The renderers and the adapters' activity methods take the session contract's
`TurnUpsert` and `Item`s, the shapes the old server-side session carried. The
host now reports each step as a row of `session_activity_items`, so a turn is
rebuilt from its rows on every change rather than each platform learning a
second shape.

What the rows do not carry is filled in from the rows' own timestamps: a turn
has no recorded start, so it is measured on the server from the first of its
steps to be recorded to the moment its end was recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from switch_core.bridges.collaboration.session.renderers.subagents import (
    background_work,
)
from switch_core.db.models import AgentSessionActivityItem
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.session_activity.visibility import ActivityViewer, shown_rows
from switch_core.sessions.contract import (
    TURN_ENDED,
    BackgroundTask,
    Item,
    TurnUpsert,
)

_ITEM_KINDS = frozenset({"user-message", "assistant-message", "tool-activity"})


@dataclass(frozen=True)
class TurnView:
    """One turn, rebuilt from its rows."""

    turn: TurnUpsert
    items: list[Item]
    # The turn's own row: where it was asked, and when it started and ended.
    row: AgentSessionActivityItem
    started_at: datetime
    # The Switch messages people steered into this turn while it ran, in the
    # order they arrived: each carries the work marker until the turn ends.
    steered_messages: list[str]
    # Each tool call's start, and its finish once it has settled, by item id.
    step_times: dict[str, tuple[datetime, datetime | None]]

    @property
    def ended(self) -> bool:
        return self.turn.status in TURN_ENDED

    @property
    def settled(self) -> bool:
        """Ended, with nothing it started still at work in the background:
        until then the turn is still at work as far as a reader can tell."""
        return self.ended and not self.in_background

    @property
    def in_background(self) -> bool:
        """Finished well, with subagents it started still at work."""
        return bool(background_work(self.items, self.turn))

    def step_seconds(self, now: datetime) -> dict[str, float]:
        """How long each tool call has run, or ran, by item id. One still open
        measures to now, or to the turn's end once the turn has ended, and so
        does one that started background work still running."""
        until = self.row.updated_at if self.ended else now
        running = set(background_work(self.items, self.turn)) | {
            " ".join(task.description.split()) for task in self.turn.background or []
        }
        starters = {
            item.item_id
            for item in self.items
            if item.kind == "tool-activity"
            and item.status == "completed"
            and " ".join((item.description or "").split()) in running
        }
        return {
            item_id: max(
                0.0,
                (
                    (now if item_id in starters else finished or until) - started
                ).total_seconds(),
            )
            for item_id, (started, finished) in self.step_times.items()
        }

    def elapsed_seconds(self, now: datetime) -> float | None:
        """How long the turn has run, or ran; None where nothing measures it.

        A queued turn has not started. An ended turn measures to when its end
        was recorded, and one whose end was recorded before its first step
        (reports arriving out of order) reports no measurement rather than a
        negative one. A turn still at work in the background measures to now,
        as a running one does: its clock is still counting.
        """
        if self.turn.status == "queued":
            return None
        if self.in_background:
            return max(0.0, (now - self.started_at).total_seconds())
        until = self.row.updated_at if self.ended else now
        elapsed = (until - self.started_at).total_seconds()
        if self.ended:
            return elapsed if elapsed >= 0 else None
        return max(0.0, elapsed)


def shown_turn(view: TurnView) -> TurnUpsert:
    """The turn as a platform that draws only how the turn stands shows it.

    One that finished but is still waiting on background work it started is
    still at work as far as a reader can tell, so it shows as running until
    the last of that work ends. Slack's renderer reads the background work
    itself, and is given the turn as it is.
    """
    if not view.in_background:
        return view.turn
    return view.turn.model_copy(update={"status": "running"})


def shown_turn_view(
    rows: list[AgentSessionActivityItem], viewer: ActivityViewer
) -> TurnView | None:
    """`turn_view` of what a messaging app's channel may see of the turn
    (`visibility.shown_rows`): no post in another room, and in a `status` room
    only blank tool calls, with no names, text, tools or subagents."""
    shown = shown_rows(rows, viewer)
    view = turn_view([each.row for each in shown])
    blanked = {each.row.item_id for each in shown if each.blanked}
    if view is None or not blanked:
        return view
    return replace(
        view,
        items=[
            item.model_copy(
                update={
                    "title": "",
                    "text": "",
                    "description": None,
                    "tool": None,
                    "subagent": False,
                }
            )
            if item.item_id in blanked
            else item
            for item in view.items
        ],
    )


def turn_view(rows: list[AgentSessionActivityItem]) -> TurnView | None:
    """The turn its rows describe, or None until its own row has been reported."""
    row = next((r for r in rows if r.item_id == TURN_ITEM_ID), None)
    if row is None:
        return None
    steps = [r for r in rows if r.kind in _ITEM_KINDS]
    items = [
        Item(
            item_id=step.item_id,
            turn_id=step.turn_id,
            revision=step.revision,
            kind=step.kind,  # type: ignore[arg-type]
            subagent=bool(step.subagent),
            status=step.status,  # type: ignore[arg-type]
            title=step.title,
            text=step.text,
            attachments=[],
            origin=None,
            delivery=step.delivery,  # type: ignore[arg-type]
            description=step.description,
            tool=step.tool,
        )
        for step in steps
    ]
    started_at = min((step.created_at for step in steps), default=row.created_at)
    return TurnView(
        turn=TurnUpsert(
            type="turn.upsert",
            turn_id=row.turn_id,
            status=row.status,  # type: ignore[arg-type]
            command_id=row.command_id,
            output_tokens=row.output_tokens,
            background=(
                [BackgroundTask.model_validate(task) for task in row.background]
                if row.background is not None
                else None
            ),
        ),
        items=items,
        row=row,
        started_at=started_at,
        steered_messages=[
            step.message_id
            for step in steps
            if step.kind == "user-message"
            and step.delivery == "steered"
            and step.message_id is not None
        ],
        step_times={
            step.item_id: (
                step.created_at,
                step.updated_at if step.status != "in-progress" else None,
            )
            for step in steps
            if step.kind == "tool-activity"
        },
    )


def status_state(
    view: TurnView,
    *,
    elapsed_seconds: float | None,
    interrupt_turn_id: str | None,
    clock_redraws: bool,
    clock_seconds: float,
    clock_until: float | None,
    closed_by_platform: bool,
    awaiting: str | None,
) -> str:
    """What the turn's message is showing, so an unchanged redraw can be skipped.

    The turn's state, its tools and its background work count. The clock
    counts only where the platform redraws for it, and then in steps of
    `clock_seconds`, until
    `clock_until` (if any): past that the clock is one value for the rest of
    the turn, so it no longer earns a redraw of its own. What the agent is saying does not: prose is
    revised on every token, and it goes out with the next change to either,
    and with the edit that ends the turn. The turn a stop control names
    counts, so a queued turn's message stops offering to stop a turn that
    has ended. So does the platform having closed the message on its own,
    since closing it changed what it shows. So does what the turn is held up
    on (`awaiting`), which comes and goes with a request rather than an item.
    """
    clock = ""
    if clock_redraws and elapsed_seconds is not None:
        if clock_until is not None and elapsed_seconds >= clock_until:
            clock = "late"
        else:
            clock = str(int(elapsed_seconds // clock_seconds))
    tools = ",".join(
        f"{item.item_id}:{item.revision}"
        for item in view.items
        if item.kind == "tool-activity"
        or (item.kind == "user-message" and item.delivery is not None)
    )
    closed = ":closed" if closed_by_platform else ""
    held = f":awaiting-{awaiting}" if awaiting else ""
    background = _background_state(view.turn)
    return (
        f"{view.turn.status}:{interrupt_turn_id or ''}:{clock}/{tools}"
        f"{closed}{held}{background}"
    )


def _background_state(turn: TurnUpsert) -> str:
    """The background work, which changes what the status says without any
    item moving: the last job ending is what lets a finished turn's status
    come down."""
    if turn.background is None:
        return ""
    return "/background:" + ",".join(task.task_id for task in turn.background)
