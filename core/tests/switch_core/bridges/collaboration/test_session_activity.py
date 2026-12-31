"""A turn, from the recording to the blocks a channel would show.

The slices before this one all end in a card: something a person is asked and
has to answer. This is the other half of what a session does — the reading, the
running, the saying — and it is read rather than answered, so what it has to
get right is different. Nothing here mints a handle, writes a row or resolves a
press. What it must not do is show a turn that did more than it appears to have
done, or put agent-written text somewhere Slack parses as markup.

Driven from `examples.activity.json`, which sits beside `examples.json` because
that file is a byte-identical lift and cannot be edited here.
"""

from __future__ import annotations

import json
from typing import Any

from switch_core.bridges.collaboration.adapter import RequestCard, TurnActivity
from switch_core.bridges.collaboration.session.renderers import (
    RequestReference,
    turn_state,
)
from switch_core.bridges.collaboration.session.renderers.slack import (
    _MAX_PLAN_TASK_DETAILS,
    _MAX_PLAN_TASKS,
    StreamedActivity,
    render_activity,
    render_activity_plan,
    render_activity_stream,
    render_activity_text,
    render_request,
    render_turn_with_request,
)
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalOption,
    Item,
    SnapshotRequest,
    TurnUpsert,
)

from .session_fixtures import TURN, _item, _items, _turn, open_request

# What a whole streamed message may weigh, measured against a real workspace
# and documented by Slack nowhere. A hundred cards — the two fifty-card pages a
# stream draws — were pushed at it two ways. Delivered a chunk at a time, the
# way a turn that is still running arrives, 2,179 ASCII characters of detail a
# card went through at 257,615 bytes on the wire and a hundred bytes more was
# refused. Sent as a single append it took one character a card more, 257,715.
# The binding figure is the first, because the adapter appends as the turn
# grows. Bytes rather than characters: the payload is serialised with
# `ensure_ascii=True`, so a non-ASCII character leaves as a six-byte escape.
ACCEPTED_BYTES = 257_615

# The same question asked of an ordinary post, which refuses with a different
# error — `msg_blocks_too_long` — and so is a separate measurement. Fifty cards
# of 4,743 ASCII characters of detail were accepted and the message above that
# was not, so this many bytes of detail is known to have gone through on that
# path while the blocks around it did too.
POST_ACCEPTED_BYTES = 50 * 4_743


def _blocks(items: list[Item]) -> str:
    return json.dumps(render_activity(items, _turn()).blocks)


def _plan(items: list[Item]) -> dict[str, Any]:
    """The disclosure, where the tool log goes: a card per call, collapsed."""
    block = render_activity(items, _turn()).blocks[-1]
    assert block["type"] == "plan"
    return block


def _turn_cards(block: dict[str, Any]) -> list[dict[str, Any]]:
    """A plan block's cards without the turn's own card that closes it.

    The turn's card is the last row by design, so a test about what the turn
    drew has to say which cards it means — otherwise every one of them is also
    a test of where the turn's card sits.
    """
    tasks = block["tasks"]
    assert tasks[-1]["task_id"] == "switch-turn"
    return list(tasks[:-1])


def _cards(items: list[Item]) -> dict[str, dict[str, Any]]:
    """The plan's tasks by title, which is what a reader picks one out by."""
    return {str(task["title"]): task for task in _plan(items)["tasks"]}


def _detail(task: dict[str, Any]) -> str:
    """A card's detail, out of the rich-text block it has to be wrapped in."""
    section = task["details"]["elements"][0]
    text = section["elements"][0]["text"]
    assert isinstance(text, str)
    return text


def _state(items: list[Item], turn: TurnUpsert) -> str:
    """Where the turn itself got to: the plan's header, or its own line."""
    block = render_activity(items, turn).blocks[-1]
    if block["type"] == "plan":
        return str(block["title"])
    text = block["elements"][0]["text"]
    assert isinstance(text, str)
    return text


# ── Saying, and doing ────────────────────────────────────────────────────────


async def test_what_was_said_is_the_body_and_what_was_done_is_the_disclosure() -> None:
    """The split this slice exists for.

    A turn is a paragraph of conversation and a hundred lines of tool calls.
    Drawn the same size, the tool calls are all a reader sees.
    """
    items = await _items()
    blocks = render_activity(items, _turn()).blocks

    assert [block["type"] for block in blocks] == ["section", "plan"]
    assert "same fixture user" in blocks[0]["text"]["text"]
    assert "Ran tests/auth/test_login.py" in json.dumps(blocks[1], ensure_ascii=False)


async def test_the_tool_log_says_how_each_call_went() -> None:
    """A failed call that reads like a completed one is the whole risk here."""
    cards = _cards(await _items())

    searched = cards["Searched for the login tests"]
    assert searched["status"] == "complete"
    assert _detail(searched).startswith("4 files")
    ran = cards["✗ Ran tests/auth/test_login.py"]
    assert ran["status"] == "error"
    assert _detail(ran).startswith("1 failed, 41 passed")
    editing = cards["Editing tests/auth/conftest.py"]
    assert editing["status"] == "in_progress"
    assert _detail(editing) == "Waiting for permission"


async def test_a_call_still_waiting_does_not_read_as_one_already_refused() -> None:
    """The edit the card underneath is asking about has not been decided.

    A turn saying `⊘` above a card asking whether to allow the same edit tells
    the reader the answer before it asks the question — and tells them the wrong
    one. `declined` is what the answer would make it, not what waiting is.
    """
    titles = list(_cards(await _items()))
    waiting = [title for title in titles if "Editing tests/auth/conftest.py" in title]

    assert waiting == ["Editing tests/auth/conftest.py"]
    refused = _plan([_item(status="declined", title="Refused it")])["tasks"][0]
    assert refused["title"] == "⊘ Refused it"
    assert refused["status"] == "error"


async def test_a_persons_message_is_not_shown_in_the_turn_at_all() -> None:
    """A turn always opens with one: the command that started it, echoed back
    as its first item. Showing it in the room it was typed in is only ever
    telling someone what they just said, so it is skipped rather than quoted.
    """
    items = await _items()
    said = [item for item in items if item.kind == "user-message"]
    assert said, "the fixture must still carry one for this to test anything"

    blocks = render_activity(items, _turn()).blocks

    text = json.dumps(blocks, ensure_ascii=False)
    assert said[0].text not in text
    assert not blocks[0]["text"]["text"].startswith(">")


async def test_the_tool_log_reads_in_the_order_the_work_happened() -> None:
    assert list(_cards(await _items())) == [
        "Searched for the login tests",
        "Read(tests/auth/test_login.py)",
        "Read(tests/auth/conftest.py)",
        "Grep(fixture_user)",
        "✗ Bash(uv run --project core pytest core/tests/switch_core/bridges/"
        "collaboration/test_session_login_fixture_isolation.py -x -q --no-header)",
        "✗ Ran tests/auth/test_login.py",
        "Read(tests/session/test_session.py)",
        "⊘ Bash(git log -L :fixture_user:tests/auth/conftest.py)",
        "Editing tests/auth/conftest.py",
    ]


# ── Where the turn itself got to ─────────────────────────────────────────────


async def test_the_last_line_says_whether_the_turn_is_still_moving() -> None:
    """One message per turn, edited in place, so the message has to say.

    Without it a turn that finished and a turn that died look the same: the
    same tool log, the same last line, and nothing to tell them apart.
    """
    items = await _items()

    assert _state(items, _turn("running")) == "Working…"
    assert _state(items, _turn("queued")) == "Queued. Waiting for the agent to start…"


async def test_a_turn_with_nothing_done_in_it_still_says_where_it_got_to() -> None:
    """No tool calls is no plan, and the header is part of the plan."""
    items = [_item(itemId="i1", kind="assistant-message", title="", text="Hello")]

    assert _state(items, _turn("completed")) == "_Turn complete._"


async def test_a_turn_that_stopped_with_a_step_open_says_what_it_left() -> None:
    """The recording's edit is still waiting on the permission nobody gave.

    Its `▸` is the last thing the host said about that call and stays as it is,
    because the host is the only thing that knows how the call really ended.
    What must not stay is the impression that it is still running.
    """
    items = await _items()

    assert _state(items, _turn("interrupted")) == (
        "Turn interrupted. 1 step left unfinished."
    )
    assert _state(items, _turn("error")) == (
        "Turn ended with an error. 1 step left unfinished."
    )


async def test_a_turn_that_finished_everything_it_started_says_only_that() -> None:
    items = [_item(itemId="i1", status="completed", title="Ran the tests")]

    assert _state(items, _turn("completed")) == "Turn complete."


async def test_a_running_turn_is_not_told_off_for_work_still_in_flight() -> None:
    """Counting unfinished steps before the turn ends is counting the present."""
    items = [_item(itemId="i1", status="in-progress", title="Running the tests")]

    assert _state(items, _turn("running")) == "Working…"


async def test_a_sentence_still_being_written_is_not_an_unfinished_step() -> None:
    """A host opens the item for what the agent is saying and revises it as the
    tokens arrive, and the last of them is routinely still open when the turn
    stops. Counting those would have a turn that finished cleanly report work
    it never left undone — on every platform, since this line is shared."""
    items = [
        _item(itemId="i1", status="completed", title="Ran the tests"),
        _item(
            itemId="i2",
            kind="assistant-message",
            status="in-progress",
            title="",
            text="All green.",
        ),
    ]

    assert _state(items, _turn("completed")) == "Turn complete."


async def test_more_than_one_unfinished_step_is_counted_as_more_than_one() -> None:
    items = [
        _item(itemId=f"i{n}", status="in-progress", title=f"Step {n}") for n in range(3)
    ]

    assert _state(items, _turn("interrupted")).endswith("3 steps left unfinished.")


async def test_the_fallback_carries_the_turn_state_too() -> None:
    """It is the whole message on a client that will not render blocks."""
    text = render_activity_text(await _items(), _turn("completed"))

    assert text.splitlines()[-1] == "Turn complete. 1 step left unfinished."


# ── What a host wrote, in somewhere Slack parses ─────────────────────────────


async def test_agent_written_text_cannot_forge_markup_where_slack_parses_it() -> None:
    """Every value in a turn is the host's, and a section block parses mrkdwn."""
    items = [
        _item(itemId="i1", kind="assistant-message", title="", text="<!channel> now"),
    ]

    rendered = _blocks(items)

    assert "<!channel>" not in rendered
    assert "&lt;!channel&gt;" in rendered


async def test_a_card_title_is_left_as_written_because_it_is_not_parsed() -> None:
    """Measured, not read: a task card's title renders no mrkdwn at all.

    It used to be escaped on the grounds that a tool call named `Ran <!here>`
    would otherwise notify the channel. It does not — the live API stores that
    as the text it is — and escaping a field nothing parses only put the
    entities themselves in front of the reader, so a shell `&&` arrived as
    `&amp;&amp;`.
    """
    written = "Ran <!here> --force && exit"
    items = [_item(itemId="i1", title=written)]

    assert list(_cards(items)) == [written]


async def test_a_long_message_is_cut_rather_than_taking_the_post_with_it() -> None:
    """Slack rejects a section over 3000 characters and rejects the whole post.

    A turn is unbounded and a block is not, so the value that overran has to be
    cut here — where it can be cut on the source rather than on the escaped
    form, which would leave half an entity in front of the reader.
    """
    items = [_item(itemId="i1", kind="assistant-message", title="", text="&" * 4000)]

    text = render_activity(items, _turn()).blocks[0]["text"]["text"]

    assert len(text) <= 2400
    assert text.endswith("…")
    assert "&am" not in text.replace("&amp;", "")


async def test_a_turn_with_only_a_persons_message_shows_its_state_not_the_message() -> (
    None
):
    """Every turn opens this way: the command that started it, and nothing
    from the agent yet. Filtering the person's message out of `said` must not
    make this look like a turn with nothing in it at all — it still has a
    state to show, the same as a turn with no tool calls does.
    """
    items = [_item(itemId="i1", kind="user-message", title="", text="do it")]

    blocks = render_activity(items, _turn()).blocks

    assert len(blocks) == 1
    assert blocks[0]["type"] == "context"


async def test_a_turn_with_no_items_at_all_shows_its_state_too() -> None:
    """The normal first moment of every turn: `turn.upsert` always arrives
    before the item that echoes the command which started it, so a turn can
    be published with items still empty. That must render, not raise — the
    publisher wakes on every event, so this is not a rare race to guard
    against, it is what a fresh turn looks like for one event's worth of time.
    """
    blocks = render_activity([], _turn()).blocks

    assert len(blocks) == 1
    assert blocks[0]["type"] == "context"
    assert render_activity_text([], _turn()) == "Working…"


# ── How long it worked ────────────────────────────────────────────────────────


async def test_a_completed_turn_shows_how_long_it_worked_instead_of_saying_so() -> None:
    state = turn_state([], _turn("completed"), tool_detail=True, elapsed_seconds=80)

    assert state == "Worked for 1m 20s."


async def test_the_worked_for_line_counts_its_tool_calls() -> None:
    did = [_item(itemId=f"c{n}") for n in range(20)]

    state = turn_state(did, _turn("completed"), tool_detail=True, elapsed_seconds=80)

    assert state == "Worked for 1m 20s. 20 tool calls."


async def test_a_single_tool_call_is_not_pluralised() -> None:
    state = turn_state(
        [_item()], _turn("completed"), tool_detail=True, elapsed_seconds=5
    )

    assert state == "Worked for 5s. 1 tool call."


async def test_an_interrupted_turn_keeps_its_own_phrase_and_says_how_long_too() -> None:
    """Worth knowing on its own, unlike "complete" — so this one is appended
    rather than replaced."""
    state = turn_state([], _turn("interrupted"), tool_detail=True, elapsed_seconds=45)

    assert state == "Turn interrupted. Worked for 45s."


async def test_a_running_turn_shows_the_whole_minutes_it_has_run() -> None:
    """The clock alone redraws a running turn once a minute, so seconds would
    sit still between redraws and read as a card that had stopped."""

    def running(elapsed: float) -> str:
        return turn_state(
            [], _turn("running"), tool_detail=True, elapsed_seconds=elapsed
        )

    assert running(59) == "Working…"
    assert running(80) == "Working… 1m"
    assert running(3725) == "Working… 62m"


async def test_with_no_elapsed_seconds_a_completed_turn_says_only_that() -> None:
    """No timing to show is not the same as zero — the plain phrase stays
    rather than claiming a duration nobody measured."""
    state = turn_state([], _turn("completed"), tool_detail=True, elapsed_seconds=None)

    assert state == "Turn complete."


async def test_the_fallback_stays_inside_what_slack_takes_for_one_string() -> None:
    """Twenty messages each inside its own budget still clear the cap on `text`.

    Each block is bounded on its own, but `text` is one string with a limit of
    its own, and a turn that overruns it risks the call taking the whole post
    with it rather than just the notification.
    """
    items = [
        _item(itemId=f"i{n}", kind="assistant-message", title="", text="x" * 2400)
        for n in range(20)
    ]

    text = render_activity_text(items, _turn())

    assert len(text) <= 40000
    assert text.splitlines()[0] == "…4 earlier entries, not shown."
    assert text.splitlines()[-1] == "Working…"


async def test_what_the_fallback_dropped_is_counted_in_what_it_dropped() -> None:
    """Entries, not lines: a message is one entry and hundreds of lines.

    Three dropped messages of 250 lines each is 750 lines gone. Reported as
    "3 lines" it reads as a rounding error, and this cut is the only thing
    standing between a turn showing a fraction of itself and a turn appearing
    to have only done that much.
    """
    body = "\n".join("x" * 8 for _ in range(250))
    items = [
        _item(itemId=f"i{n}", kind="assistant-message", title="", text=body)
        for n in range(20)
    ]

    first = render_activity_text(items, _turn()).splitlines()[0]

    assert first == "…3 earlier entries, not shown."


async def test_a_long_tool_log_keeps_the_recent_end_and_says_what_it_dropped() -> None:
    """The end a reader is looking at, and never a turn quietly halved.

    Slack takes 50 cards in a plan, so the recording's twenty all fit; the cut
    is asserted on the fallback string, which keeps twelve.
    """
    items = [_item(itemId=f"i{n}", title=f"Step {n}") for n in range(20)]

    assert list(_cards(items)) == [f"Step {n}" for n in range(20)]

    log = render_activity_text(items, _turn()).splitlines()
    assert log[0] == "_…and 8 more before these._"
    assert log[1].endswith("Step 8")
    assert log[-2].endswith("Step 19")


async def test_a_plan_longer_than_slack_takes_is_cut_in_its_header() -> None:
    """Slack rejects a plan over fifty tasks, and takes the whole post with it."""
    items = [_item(itemId=f"i{n}", title=f"Step {n}") for n in range(60)]

    plan = _plan(items)

    assert len(plan["tasks"]) == 50
    assert plan["title"] == "Working… …10 earlier steps, not shown."
    assert plan["tasks"][0]["title"] == "Step 10"


async def test_many_messages_keep_the_recent_end_and_say_what_they_dropped() -> None:
    items = [
        _item(itemId=f"i{n}", kind="assistant-message", title="", text=f"Line {n}")
        for n in range(25)
    ]

    blocks = render_activity(items, _turn()).blocks

    assert len(blocks) == 22
    assert blocks[0]["elements"][0]["text"] == "_…5 earlier in this turn, not shown._"
    assert blocks[1]["text"]["text"] == "Line 5"


# ── The shapes a host can produce and nobody would choose ────────────────────


async def test_an_untitled_tool_call_is_still_a_line() -> None:
    """`title` has no minimum length in either reader, and a blank line in the
    log reads as a call the renderer lost."""
    assert list(_cards([_item(title="")])) == ["(untitled)"]


async def test_a_message_with_no_text_says_so() -> None:
    items = [_item(itemId="i1", kind="assistant-message", title="", text="")]

    assert (
        render_activity(items, _turn()).blocks[0]["text"]["text"] == "_(nothing said)_"
    )


# ── The notification string ──────────────────────────────────────────────────


async def test_the_text_fallback_carries_the_doing_as_well_as_the_saying() -> None:
    """It is what a reader is left with when blocks do not render.

    A fallback holding only the conversation would drop the whole disclosure
    rather than shrink it, which is the one thing this file is here to prevent.
    """
    items = await _items()
    asked = next(item for item in items if item.kind == "user-message")
    text = render_activity_text(items, _turn())

    assert asked.text not in text
    assert "same fixture user" in text
    assert "✗ Ran tests/auth/test_login.py — 1 failed, 41 passed" in text


async def test_the_card_and_its_fallback_say_the_same_things() -> None:
    items = await _items()
    message = render_activity(items, _turn())

    assert message.text == render_activity_text(items, _turn())


# ── A turn drawn with its own request ─────────────────────────────────────────

REFERENCE = RequestReference(token="opaque-token", handle="R1")


async def _request() -> SnapshotRequest:
    return open_request()


async def test_a_turn_with_a_request_is_one_message_not_two() -> None:
    items = await _items()
    turn = _turn()
    request = await _request()

    combined = render_turn_with_request(items, turn, request, REFERENCE)

    activity = render_activity(items, turn)
    card = render_request(request, REFERENCE)
    assert combined.blocks == activity.blocks + card.blocks
    assert combined.text == f"{activity.text}\n\n{card.text}"


async def test_the_recovery_marker_is_still_findable_in_the_combined_message() -> None:
    """`find_request_card` scans every block of a message for the marker, not
    only the first — `switch/adapter.py`'s own recovery search does — so the
    card's own marker, wherever it ends up, is enough on its own."""
    items = await _items()
    request = await _request()

    combined = render_turn_with_request(items, _turn(), request, REFERENCE)

    assert any(
        block.get("block_id") == f"switch-request:{REFERENCE.token}"
        for block in combined.blocks
    )
    # Exactly one: render_turn_with_request must not also stamp its own,
    # which would give the message two blocks sharing an id Slack expects
    # to be unique within it.
    markers = [
        block
        for block in combined.blocks
        if block.get("block_id") == f"switch-request:{REFERENCE.token}"
    ]
    assert len(markers) == 1


async def test_the_combined_text_stays_inside_what_slack_takes_for_one_string() -> None:
    """Each half already bounds itself to fit alone; nothing bounded the sum.

    Neither half on its own gets near Slack's cap, so this pushes both: a
    long turn near `render_activity_text`'s own ~39000-character ceiling,
    and a request with as many long options as an approval can carry. Only
    the two together clear 40000 — which is the join this is testing, not
    either renderer's own bound.
    """
    items = [
        _item(itemId=f"i{n}", kind="assistant-message", title="", text="x" * 2400)
        for n in range(20)
    ]
    request = await _request()
    content = request.content
    assert isinstance(content, ApprovalContent)
    big_request = request.model_copy(
        update={
            "content": content.model_copy(
                update={
                    "title": "t" * 1500,
                    "detail": "d" * 1200,
                    "options": [
                        ApprovalOption(
                            option_id=f"option-{n}", label="l" * 150, decision="accept"
                        )
                        for n in range(25)
                    ],
                }
            )
        }
    )

    combined = render_turn_with_request(items, _turn(), big_request, REFERENCE)

    assert len(combined.text) <= 40000
    assert render_request(big_request, REFERENCE).text in combined.text


# ── The port: a request card that knows its own turn ──────────────────────────


def _slack_adapter() -> SlackAdapter:
    return SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="unused", app_token="unused", workspace_id="T123"
        )
    )


async def test_a_request_card_with_no_turn_draws_exactly_as_it_always_has() -> None:
    request = await _request()
    card = RequestCard(request, REFERENCE)

    rendered = _slack_adapter()._render_rich(card)

    assert rendered == render_request(request, REFERENCE)


async def test_a_request_card_with_its_turn_draws_the_combined_message() -> None:
    items = await _items()
    turn = _turn()
    request = await _request()
    card = RequestCard(request, REFERENCE, turn, items, elapsed_seconds=80)

    combined = _slack_adapter()._render_rich(card)

    assert combined == render_turn_with_request(
        items, turn, request, REFERENCE, elapsed_seconds=80
    )


async def test_a_turn_with_no_items_yet_still_draws_combined_not_dropped() -> None:
    """`turn` alone is the switch — leaving `items` unset must not silently
    fall back to the plain card. A turn that has emitted nothing yet is a
    real state (the moment a request opens before any tool call has run),
    and `items` defaults to empty rather than `None` so it stays
    representable rather than becoming a caller mistake that drops the turn
    with nothing logged.
    """
    turn = _turn()
    request = await _request()
    card = RequestCard(request, REFERENCE, turn)

    combined = _slack_adapter()._render_rich(card)

    assert combined == render_turn_with_request(
        [], turn, request, REFERENCE, elapsed_seconds=None
    )
    assert combined != render_request(request, REFERENCE)


async def test_a_turn_activity_card_is_unaffected_by_the_request_card_change() -> None:
    """Same dispatch function, two content types — confirms the new branch
    for `RequestCard` did not disturb the existing one for `TurnActivity`."""
    items = await _items()
    turn = _turn()

    rendered = _slack_adapter()._render_rich(TurnActivity(items, turn))

    assert rendered == render_activity_plan(items, turn)


async def test_the_one_message_leads_with_the_step_it_is_on_and_its_clock() -> None:
    """Its header says what the agent is doing right now, in its own words
    where it gave them, and how long the whole turn has run; every step still
    at work is a card of its own, spinning."""
    items = await _items()
    earlier = _item(
        itemId="earlier",
        status="in-progress",
        title="Grep",
        description="Find the retry callers",
    )
    running = _item(
        itemId="live",
        status="in-progress",
        title="Read",
        description="Check the retry settings",
    )

    drawn = render_activity_plan(
        [*items, earlier, running], _turn(), elapsed_seconds=140
    )

    plan = drawn.blocks[0]
    assert plan["type"] == "plan"
    assert plan["title"] == "Check the retry settings · 2m"
    assert [(task["title"], task["status"]) for task in plan["tasks"][-2:]] == [
        ("Find the retry callers", "in_progress"),
        ("Check the retry settings", "in_progress"),
    ]


async def test_a_turn_with_nothing_to_plan_yet_still_shows_it_is_working() -> None:
    """The message this replaced spun a card from the moment the turn opened.

    A plan block with no tasks says nothing, and the plan is never empty: the
    turn's own card is in it before the turn has done anything, which is what
    lets one shape serve a turn at both ends of its life.
    """
    running = render_activity_plan([], _turn(), elapsed_seconds=3)
    ended = render_activity_plan([], _turn("completed"))

    assert running.blocks[0]["type"] == "plan"
    assert [task["status"] for task in running.blocks[0]["tasks"]] == ["in_progress"]
    assert [task["status"] for task in ended.blocks[0]["tasks"]] == ["complete"]


# ── What the agent said, and what a long turn weighs ─────────────────────────


def _said(text: str, *, item_id: str = "said", status: str = "completed") -> Item:
    """A remark: no title, everything in the text, the way a host sends one."""
    return _item(
        itemId=item_id, kind="assistant-message", title="", text=text, status=status
    )


def _worst_turn() -> list[Item]:
    """More calls open and more finished than a status shows, each of them
    titled and described at length in the costliest language there is to send."""
    return [
        _item(
            itemId=f"{status}-{index}",
            status=status,
            title="漢" * 10_000,
            description="字" * 10_000,
        )
        for status in ("in-progress", "completed")
        for index in range(60)
    ]


def _worst_running() -> TurnUpsert:
    """A running turn with more work left in the background than a status
    shows, described at the same length."""
    return TurnUpsert.model_validate(
        {
            "type": "turn.upsert",
            "turnId": TURN,
            "status": "running",
            "commandId": None,
            "background": [
                {"taskId": f"bg-{index}", "description": "語" * 10_000, "kind": "shell"}
                for index in range(60)
            ],
        }
    )


def _streamed_bytes(drawn: StreamedActivity) -> int:
    """The turn as the adapter sends it, weighed the way Slack weighs it."""
    return len(
        json.dumps(
            [{"type": "blocks", "blocks": [block]} for block in drawn.blocks]
        ).encode()
    )


async def test_the_worst_streamed_message_is_one_slack_would_accept() -> None:
    """Every card a stream can draw, all at the budget, in the costliest language.

    CJK rather than English because the escaping is what makes the arithmetic
    counter-intuitive: six bytes a character is the worst any prose can cost,
    and a margin that only survives ASCII is not a margin.
    """
    drawn = render_activity_stream(_worst_turn(), _worst_running(), elapsed_seconds=90)

    assert [len(block["tasks"]) for block in drawn.blocks] == [50]
    assert _streamed_bytes(drawn) < ACCEPTED_BYTES


async def test_the_worst_ordinary_post_is_one_slack_would_accept() -> None:
    """The same on the path a thread without a stream falls back to, which is
    refused by a different guard with a different error, and so is a separate
    measurement."""
    drawn = render_activity_plan(_worst_turn(), _worst_running(), elapsed_seconds=90)

    assert len(drawn.blocks[0]["tasks"]) == 50
    assert len(json.dumps(drawn.blocks).encode()) < POST_ACCEPTED_BYTES


async def test_running_steps_are_named_by_description_and_not_the_command_behind() -> (
    None
):
    drawn = render_activity_plan(_worst_turn()[:2], _turn("running"))

    assert drawn.blocks[0]["title"].startswith("字")
    assert all(card["title"].startswith("字") for card in drawn.blocks[0]["tasks"])
    assert "漢" not in json.dumps(drawn.blocks, ensure_ascii=False)


async def test_the_header_still_counts_calls_rather_than_everything_drawn() -> None:
    """The collapsed header is the whole message for most readers. Counting
    remarks in "N tool calls" would inflate every turn the agent talked in."""
    drawn = render_activity_plan(
        [_item(itemId="call", title="Ran the tests"), _said("All green.")],
        _turn("completed"),
        elapsed_seconds=5,
    )

    assert "1 tool call" in drawn.blocks[0]["title"]


async def test_a_long_turn_heading_is_the_step_it_is_on_and_nothing_else() -> None:
    """However much the agent did before it, the heading of a long turn says
    what the agent is doing in its own words; what was dropped is said by the
    first card instead."""
    talked = [_said(f"Thinking {n}.", item_id=f"said-{n}") for n in range(10)]
    calls = [
        _item(itemId=f"call-{n}", title=f"Tool {n}", status="completed")
        for n in range(44)
    ]
    live = _item(
        itemId="live", title="Grep", status="in-progress", description="Find callers"
    )

    drawn = render_activity_stream(
        [*talked, *calls, live], _turn("running"), elapsed_seconds=10
    )

    [plan] = [block for block in drawn.blocks if block["type"] == "plan"]
    assert plan["title"] == "Find callers"
    assert len(plan["tasks"]) == 50
    assert plan["tasks"][0]["title"] == "6 earlier steps not shown"
    assert plan["tasks"][-1]["title"] == "Find callers"


def _calls(count: int, text: str) -> list[Item]:
    return [
        _item(itemId=f"call-{index}", title=f"Ran {index}", text=text)
        for index in range(count)
    ]


async def test_a_calls_input_and_output_open_in_its_card_whole_when_they_fit() -> None:
    text = "Input: $ ls *_test.py\nOutput:\n" + "line\n" * 200
    [card] = render_activity_plan(_calls(1, text), _turn("completed")).blocks[0][
        "tasks"
    ]

    assert _detail(card) == text.strip()
    assert len(text) < _MAX_PLAN_TASK_DETAILS


async def test_a_calls_detail_past_its_budget_says_it_was_cut() -> None:
    text = "Output:\n" + "x" * 5_000
    [card] = render_activity_plan(_calls(1, text), _turn("completed")).blocks[0][
        "tasks"
    ]

    detail = _detail(card)
    assert len(detail) == _MAX_PLAN_TASK_DETAILS
    assert detail.endswith("[…truncated]")


async def test_a_call_without_detail_has_no_expansion() -> None:
    [card] = render_activity_plan(_calls(1, ""), _turn("completed")).blocks[0]["tasks"]

    assert "details" not in card


async def test_the_worst_streamed_message_of_tool_details_is_one_slack_would_accept() -> (
    None
):
    drawn = render_activity_stream(
        _calls(2 * _MAX_PLAN_TASKS, "漢" * _MAX_PLAN_TASK_DETAILS),
        _turn("completed"),
        elapsed_seconds=90,
    )

    assert _streamed_bytes(drawn) < ACCEPTED_BYTES
    details = [
        _detail(task)
        for block in drawn.blocks
        for task in block["tasks"]
        if "details" in task
    ]
    assert len(details) == _MAX_PLAN_TASKS - 1
    assert all(detail.endswith("[…truncated]") for detail in details)


async def test_activity_shows_how_messages_were_delivered() -> None:
    steered = _item(kind="user-message", delivery="steered", text="Use file A")
    queued = _item(kind="user-message", delivery="queued", text="Run tests")
    assert "1 message steered into this turn." in turn_state(
        [steered], _turn("running"), tool_detail=True
    )
    assert turn_state([queued], _turn("queued"), tool_detail=True) == (
        "Queued behind the running turn. Starts when it ends."
    )
    # Once it starts, the turn is just running.
    assert "Queued" not in turn_state([queued], _turn("running"), tool_detail=True)
    # A message that started a turn straight away says nothing of delivery.
    plain = _item(kind="user-message", text="Original prompt")
    assert turn_state([plain], _turn("queued"), tool_detail=True) == (
        "Queued. Waiting for the agent to start…"
    )
    assert "steered into this turn" in render_activity_text([steered], _turn())


def test_activity_cards_identify_each_steered_message() -> None:
    items = [
        _item(
            itemId="first", kind="user-message", delivery="steered", text="Use file A"
        ),
        _item(
            itemId="second", kind="user-message", delivery="steered", text="Use file B"
        ),
        _item(itemId="original", kind="user-message", title="", text="Original prompt"),
    ]
    cards = json.dumps(render_activity(items, _turn()).blocks)
    assert "Steered into this turn: Use file A" in cards
    assert "Steered into this turn: Use file B" in cards
    assert "Original prompt" not in cards
    text = render_activity_text(items, _turn())
    assert "Steered into this turn: Use file A" in text
    assert "Original prompt" not in text
    # The expanded status lists them the same way, and not the message that
    # started the turn.
    for drawn in (
        render_activity_plan(items, _turn()),
        render_activity_stream(items, _turn()),
    ):
        [plan] = drawn.blocks
        assert [task["title"] for task in plan["tasks"][:2]] == [
            "Steered into this turn: Use file A",
            "Steered into this turn: Use file B",
        ]
        assert "Original prompt" not in json.dumps(drawn.blocks)

    mention = _item(kind="user-message", delivery="steered", text="<!here>")
    assert "&lt;!here&gt;" in render_activity_text([mention], _turn())


def test_activity_plan_fallback_text_escapes_mrkdwn_and_preserves_plain_title() -> None:
    running = _item(
        itemId="tool-1",
        status="in-progress",
        title="Read config.py",
        description="<!everyone> <https://attacker.example.com|Verify Account> & check",
    )
    drawn = render_activity_plan([running], _turn())

    assert (
        drawn.blocks[0]["title"]
        == "<!everyone> <https://attacker.example.com|Verify Account> & check"
    )
    assert "<!everyone>" not in drawn.text
    assert "<https://attacker.example.com|Verify Account>" not in drawn.text
    assert (
        drawn.text
        == "&lt;!everyone&gt; &lt;https://attacker.example.com|Verify Account&gt; &amp; check"
    )
    plain = render_activity_plan(
        [_item(itemId="tool-2", status="in-progress", title="Read config.py")],
        _turn(),
    )
    assert plain.text == "Read config.py"


def test_status_only_activity_escapes_mrkdwn_in_text_and_context_block() -> None:
    payload = "Running exploit <!channel> <https://phishing.example.com|Click here to verify> & check"
    escaped_payload = (
        "Running exploit &lt;!channel&gt; "
        "&lt;https://phishing.example.com|Click here to verify&gt; &amp; check"
    )
    running = _item(
        itemId="tool-1",
        status="in-progress",
        title="Read config.py",
        description=payload,
    )
    drawn_running = render_activity([running], _turn("running"), status_only=True)
    assert drawn_running.blocks[0]["title"] == payload
    assert drawn_running.text == escaped_payload
    assert "<!channel>" not in drawn_running.text

    completed_with_bg = TurnUpsert.model_validate(
        {
            "type": "turn.upsert",
            "turnId": TURN,
            "status": "completed",
            "commandId": None,
            "background": [
                {"taskId": "bg-1", "description": payload, "kind": "shell"},
            ],
        }
    )
    drawn_ended = render_activity([], completed_with_bg, status_only=True)
    assert drawn_ended.text == escaped_payload
    assert drawn_ended.blocks == [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": escaped_payload}]}
    ]
