"""A turn and a request, for a platform that draws them in plain body text.

Slack has cards: Block Kit for the turn and for the request, with the text
forms beside them as the notification string (`slack.py`). Nothing here is a
smaller version of those. This is what a platform gets when the message body
*is* the artefact — Mattermost today — so the shapes are chosen for a reader
looking at a paragraph rather than at a card, and for a writer who has one
message to say everything in.

Four renderings live here:

- `turn_summary` — the oldest and the least: the last thing the agent said and
  whether the turn is still going. What a platform falls back to with no
  activity presentation of its own.
- `turn_status` — the compact one a platform edits in place while a turn runs:
  where the turn got to, how long it has been going, what it is doing now, how
  the tool calls went. One message, edited, never a second one.
- `activity_log` — the calls behind that status and what the agent said while
  making them, one to a line. Not part of the status and not posted beside it:
  what a platform draws where it has somewhere to put a list, which on Discord
  is a message only the reader who asked for it can see.
- `request_summary` — the text form of a request, in every state it can be in,
  with the typed-answer grammar the card is asking for spelled out against
  this particular form.

`escape`, `limit` and `markup` are the platform's: every value that came from a
host is host text and needs neutralising the way that platform's body text
does, the result has to fit inside one message rather than assume there is room
to spare, and emphasis, a copyable literal and a link are spelled the way the
platform spells them. A numbered list is plain text either way. What is still
assumed of a platform arriving here is only that it renders those three marks
somehow; one that renders none of them is better served by a renderer of its
own than by a `Markup` that returns its argument.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from switch_core.sessions.contract import (
    TURN_ENDED,
    ApprovalContent,
    ApprovalOption,
    ApprovalResult,
    DecidedBy,
    Item,
    Question,
    QuestionOption,
    QuestionsContent,
    QuestionsResult,
    SnapshotRequest,
    TurnUpsert,
)

from . import (
    CLOSED,
    NO_OPTIONS,
    STEERED_MARKER,
    Drawn,
    Markup,
    RequestReference,
    example_value,
    is_steered,
    offered_controls,
    offered_picks,
    surface_label,
    turn_state,
    unanswerable,
)
from .subagents import is_tool_call, subagent_lines

_CONSOLE = "Open in Switch Console"

# What a card says when it could not show all of itself. The reader is told the
# count rather than left to notice; where the rest of it is comes from the
# footer, which a cut body always replaces with `_TOO_BIG`.
_CUT = "…{left} more not shown."

# What an open request says in place of "Reply with `R42 1`" when it could not
# be shown faithfully — an option cut short of what distinguishes it, a
# question left out. Answering by number means answering the numbers on the
# screen, so a form that is not all on the screen stops asking to be answered
# there and names the place it can be.
# The least room worth spending on a prompt. Below this a cut prompt is a word
# and an ellipsis, which says nothing the title did not; it is left out.
_PROMPT_FLOOR = 40

_TOO_BIG = (
    "Too long to show in full here, so it cannot be answered from this "
    f"message. {_CONSOLE} to read and answer it."
)

# How a tool call went, in one character: read at a glance and down the left
# edge of a line rather than as a sentence. The same glyphs `slack.py` uses,
# so the two platforms do not spell the same outcome differently.
_OUTCOME = {
    "in-progress": "▸",
    "completed": "✓",
    "failed": "✗",
    "declined": "⊘",
}

# How much of one call's name and result the log prints. The same two ceilings
# `slack.py` uses, so the same call does not read as a different length
# depending on which platform showed it. How many lines there is room for is
# left to the message budget, which is the only real bound on a platform whose
# log is body text.
_LOG_TITLE = 200
_LOG_DETAIL = 120
# What one call's input and output may take in the log, which is read on
# request; the lines of a longer detail follow the call's own line, indented.
_LOG_TOOL_DETAIL = 1500
_LOG_DETAIL_INDENT = "  "
_LOG_CUT_DETAIL = "\n[…truncated]"

_LOG_UNTITLED = "(untitled)"
_LOG_EMPTY = "No activity."
_LOG_EMPTY_YET = "No activity yet."
_LOG_CUT = "…{left} earlier in this turn, not shown."

# What kind of line this is, in the column before the outcome. Slack draws the
# distinction with a card icon; a platform whose log is body text has only the
# line, so the kind gets a glyph of its own rather than being left for a reader
# to infer from the outcome. Two columns each answering one question are read
# faster than one column answering whichever question suits the line.
_TOOL_MARKER = "⌗"

# What the agent said, and how much of it. The marker is not one of the outcome
# glyphs because a sentence has no outcome, and a tick beside one would read as
# a call that succeeded — which is also why a remark occupies the kind column
# alone and leaves the outcome column empty. The ceiling is a call's two
# ceilings added, so neither kind of line is the systematically longer one.
SAID_MARKER = "❝"
_LOG_SAID_TEXT = _LOG_TITLE + _LOG_DETAIL

# What a reader is told, privately and in place of the log, when the press
# asking for it cannot be answered. Said rather than left silent: a button that
# answers with nothing reads as the platform having dropped the press, and the
# reader goes on pressing it.
#
# Here rather than in each adapter because a reader on two platforms is one
# reader, and the same refusal worded two ways reads as two different problems.
# Which of these applies is the adapter's to decide — only it knows who pressed
# and what the platform would say about them.
ACTIVITY_GONE = (
    "There is no activity behind this message any more. It may belong to a "
    "session that has since been removed."
)
# Two refusals rather than one, because a refused press has two quite different
# causes and the reader can act on only one of them. They are separate
# constants and not one parameterised sentence so that a site has to choose
# which fact it established: the whole defect this replaced was a single string
# asserting the stronger of the two wherever either had happened.
#
# Not "no longer": this is as often a reader who never had access as one whose
# access was taken away.
ACTIVITY_NOT_A_MEMBER = (
    "You are not in the conversation this turn was published into, so its "
    "activity is not shown."
)
# What a platform's permissions establish, where it has them to consult. Kept
# apart from membership because they are not the same claim: an open Mattermost
# channel is readable by people who have not joined it, so membership is the
# narrower fact and saying "cannot read" on the strength of it is a claim
# nothing checked.
ACTIVITY_UNREADABLE = (
    "You cannot read the conversation this turn was published into, so its "
    "activity is not shown."
)
# Nothing was established at all — the bridge is disconnected, the platform
# would not answer, or the destination has no audience this can consult. The
# refusal stands either way, since an audience that cannot be established is
# one nothing should be disclosed to, but it is not the reader's doing and the
# sentence must not blame them for it.
ACTIVITY_AUDIENCE_UNKNOWN = (
    "Switch could not establish who may read the conversation this turn was "
    "published into, so its activity is not shown."
)
ACTIVITY_FAILED = (
    "Switch could not read this turn's activity just now. Try again, or open "
    "the session in Switch Console."
)

# The one-line status, state by state. Words a reader can act on, in the order
# a conversation reads them: what is happening, then for how long.
_THINKING_LINE = "Thinking…"
_QUEUED_LINE = "Queued: waiting for the agent to start"
_QUEUED_BEHIND_LINE = "Queued: starts when the current turn ends"
_AWAITING_LINE = {
    "approval": "Waiting for approval",
    "answer": "Waiting for an answer",
}
_ENDED_LINE = {
    "completed": "Done",
    "interrupted": "Stopped",
    "error": "Failed",
}
# How much of the running call's title the line shows: enough to recognise a
# command, short enough to stay one line on a phone.
_LINE_TITLE = 60

_OUTCOME_WORDS = {
    "in-progress": "running",
    "completed": "done",
    "failed": "failed",
    "declined": "declined",
}

# What the heading says where the outcome cannot. A resolved card names the
# option that was chosen instead, so "Permission answered" is left for the one
# case that earns it: answered, but the host never said with what.
_HEADINGS = {
    "open": "Permission needed",
    "submitting": "Permission needed",
    "resolved": "Permission answered",
    "closed": "Closed",
}

# How far an "accept for this session" option reaches. One copy, because the
# open form and the answered one are describing the same thing and a reader
# comparing them should not have to work out that they agree.
_FOR_SESSION = " (applies for the rest of this session)"

# The labels that have already said it: the whole label, matched whole, and
# only ones Switch itself writes. `console/packages/agent-providers/src/`
# mints these for the hosts that report a bare decision — Claude Code, Codex
# and OpenCode respectively — and `test_session_provider_labels.py` fails if
# that list grows a label this one does not have.
#
# Recognition rather than reading, because a label is host text and a mention
# of the session is not a statement about how long an approval lasts. "Inspect
# this session" is two options' subject, not their reach, and suppressing the
# suffix there leaves the accept and the accept-for-session choices identical
# on the screen — the exact confusion the suffix exists to prevent. Gemini and
# Cursor pass their host's own wording straight through, so everything from
# them lands in the fallback, which is to say it.
_LABELS_STATING_THE_SESSION = frozenset(
    {
        "allow for this session",
        "approve for this session",
        "allow for the rest of this session",
    }
)

_QUESTION_HEADINGS = {
    "open": "Questions",
    "submitting": "Questions",
    "resolved": "Questions answered",
    "closed": "Questions closed",
}


def turn_summary(
    items: list[Item],
    turn: TurnUpsert,
    *,
    escape: Callable[[str], str],
    limit: int,
) -> str:
    """One or two lines: what the agent last said, and where the turn got to.

    Only the agent's own words. A person's message is skipped rather than
    taken as `items[-1]`: there is no card here to attribute it against the
    way Slack's does, and a prompt or a mid-turn interjection shown bare on
    its own line reads as the agent having said it.

    The state line is the one thing that always survives whole — it is a
    handful of words from a fixed vocabulary, never host text — so what gets
    cut when the budget is tight is what was said, not whether the turn is
    still going.
    """
    state = turn_state(items, turn, tool_detail=True)
    children = subagent_lines(
        items, fit=lambda text, size: _fit(text, size, escape=escape)
    )
    for line in children:
        if len(state) + len(line) + 1 > limit:
            break
        state += f"\n{line}"
    said = [item for item in items if item.kind == "assistant-message"]
    if not said:
        return _truncate(state, limit)

    remaining = limit - len(state) - 1  # 1 for the newline between them
    if remaining <= 0:
        return _truncate(state, limit)

    text = said[-1].text
    body = (
        _fit(text, remaining, escape=escape)
        if text
        else _truncate("(nothing said)", remaining)
    )
    return f"{body}\n{state}"


def turn_status(
    items: list[Item],
    turn: TurnUpsert,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    elapsed_seconds: float | None = None,
    mention: str | None = None,
    error_summary: str | None = None,
    tool_detail: bool,
    current_step: bool = False,
) -> str:
    """A turn's progress, compact enough to live in one message that is edited.

    Deliberately not the transcript. The agent's reply reaches the channel on
    its own, as a message, the way it always has; this is the thing beside it
    that says the turn is still running and roughly what it is doing. Repeating
    the reply here would put every paragraph in the channel twice — which is
    what `turn_summary` does, and why a platform publishing SDK sessions wants
    this instead.

    Three lines at most, and usually one:

    - where the turn got to and how long it has taken;
    - what it is doing right now, while it is still doing something;
    - how the tool calls went, once there is more than one outcome to report.

    `tool_detail` says whether this platform reports tool activity at all, and
    a platform can decline it. Where the status shares the conversation with
    everything else that is said there, the tool of the moment and a count of
    healthy calls are both noise: the state and its duration are the record.

    What survives declining it is what a reader has to act on — a call that
    failed or was declined is an outcome, not chatter about progress, and it
    is reported wherever the turn is.

    `error_summary` is the attention slot rather than the status: a distinct
    problem somebody has to act on, said in one sentence with the mention that
    makes it reach them. It stands in for the state line, which under it would
    only be reporting a turn that is, by definition, not getting anywhere.

    `current_step` adds the "Now: …" line on a platform that declines the rest
    of the tool detail, for a running turn whose card otherwise only says it is
    working: the step of the moment is the live part of the card there.

    The time is exact while the turn runs: every platform drawing this redraws
    a card when the turn changes and never on a timer, so whole minutes would
    leave it reading the same through every change of the first minute.

    `mention` is already in the platform's own syntax and is not escaped: it is
    the adapter's, resolved from an id Switch holds, never host text.
    """
    budget = _room(limit, mention)
    if error_summary:
        return _mentioned(mention, _truncate(f"⚠️ {error_summary}", budget))

    state = turn_state(
        items,
        turn,
        tool_detail=tool_detail,
        elapsed_seconds=elapsed_seconds,
        running_clock="exact",
    )
    head = markup.bold(state)

    lines = [head]
    spent = len(head)
    for item in items:
        if item.kind != "user-message" or not in_activity_log(item):
            continue
        line = _log_line(item, escape=escape)
        if spent + len(line) + 1 > budget:
            break
        lines.append(line)
        spent += len(line) + 1
    for line in subagent_lines(
        items, fit=lambda text, size: _fit(text, size, escape=escape)
    ):
        if spent + len(line) + 1 > budget:
            break
        lines.append(line)
        spent += len(line) + 1
    did = [item for item in items if is_tool_call(item)]
    for line in _doing(
        did,
        turn,
        escape=escape,
        budget=budget,
        tool_detail=tool_detail,
        current_step=current_step,
    ):
        if spent + len(line) + 1 > budget:
            break
        lines.append(line)
        spent += len(line) + 1
    return _mentioned(mention, "\n".join(lines))


def _doing(
    did: list[Item],
    turn: TurnUpsert,
    *,
    escape: Callable[[str], str],
    budget: int,
    tool_detail: bool,
    current_step: bool,
) -> list[str]:
    """The optional lines under the state: what is running, and how it is going.

    Both are dropped when the state line already says it. A turn that has ended
    gets its total from `turn_state` ("Worked for 2m 5s. 7 tool calls."), so the
    only count worth adding is one the total hides — a call that failed or was
    declined reads as a completed turn otherwise.

    Nothing here says a finished turn is running. A call the host never closed
    keeps the status the host gave it, because the host is the only thing that
    knows how it ended, but counting it as present-tense activity under a
    headline saying the turn is over describes a turn nobody has. What the turn
    left behind is `turn_state`'s to report, in the tense that belongs to it.
    """
    if not did:
        return []
    lines: list[str] = []
    ended = turn.status in TURN_ENDED
    if (tool_detail or current_step) and not ended:
        current = next(
            (item for item in reversed(did) if item.status == "in-progress"), None
        )
        item = current or did[-1]
        label = "Now" if current else "Last"
        title = item.title or "Tool call"
        lines.append(f"{label}: {_fit(title, max(1, budget // 4), escape=escape)}")

    counts = {
        status: sum(1 for item in did if item.status == status) for status in _OUTCOME
    }
    unwell = counts["failed"] + counts["declined"]
    if not unwell and (ended or not tool_detail):
        return lines
    if ended or not tool_detail:
        counts["in-progress"] = 0
    if not tool_detail:
        counts["completed"] = 0
    tally = " · ".join(
        f"{_OUTCOME[status]} {count} {_OUTCOME_WORDS[status]}"
        for status, count in counts.items()
        if count
    )
    if tally:
        lines.append(tally)
    return lines


def turn_line(
    items: list[Item],
    turn: TurnUpsert,
    *,
    markup: Markup,
    escape: Callable[[str], str],
    limit: int,
    clock: str | None,
    awaiting: str | None,
) -> str:
    """A turn's progress as one short line: what it is doing and for how long.

    For a platform where the status sits in the conversation itself, between
    the messages people are reading, rather than in a thread of its own. There
    every extra line is a line of the conversation, so this says only the
    moment's state — thinking, the call running now, waiting its turn, how it
    ended — and leaves the steps behind it to the activity log.

    Words carry the meaning and nothing hangs on a symbol: a screen reader
    reads "x-shaped bullet" for ✗ and skips ⌗, so "Failed" says it instead.

    `clock` is the elapsed time already spelled the platform's way, which may
    be markup of its own (a timestamp the client keeps current), or None where
    nothing measures it. A queued turn has not started and shows none.

    `awaiting` is what a running turn is held up on ("approval" or "answer"),
    which comes first: the call waiting on permission is still marked in
    progress, and the line must not say it is running what nobody allowed yet.
    """
    if turn.status == "queued":
        queued_behind = any(
            item.kind == "user-message" and item.delivery == "queued" for item in items
        )
        return _truncate(_QUEUED_BEHIND_LINE if queued_behind else _QUEUED_LINE, limit)
    timed = f" ({clock})" if clock else ""
    if turn.status in TURN_ENDED:
        calls = [item for item in items if is_tool_call(item)]
        outcomes = [
            _calls(sum(1 for item in calls if item.status == status), word)
            for status, word in (("failed", "failed"), ("declined", "declined"))
            if any(item.status == status for item in calls)
        ]
        tail = "".join(f" · {outcome}" for outcome in outcomes)
        return _truncate(f"{_ENDED_LINE[turn.status]}{timed}{tail}", limit)
    if awaiting is not None:
        return _truncate(f"{_AWAITING_LINE[awaiting]}{timed}", limit)
    running = next(
        (
            item
            for item in reversed(items)
            if item.kind == "tool-activity" and item.status == "in-progress"
        ),
        None,
    )
    if running is None:
        return _truncate(f"{_THINKING_LINE}{timed}", limit)
    title = " ".join((running.title or "").split()) or "a tool"
    room = max(1, min(_LINE_TITLE, limit - len(timed) - len("Running subagent: ") - 4))
    if running.subagent:
        what = f"Running subagent: {_fit(title, room, escape=escape)}"
    else:
        what = (
            f"Running {markup.code(_fit(title, room, escape=markup.literal(escape)))}"
        )
    return f"{what}{timed}"


def _calls(count: int, outcome: str) -> str:
    return f"{count} tool {'call' if count == 1 else 'calls'} {outcome}"


def in_activity_log(item: Item) -> bool:
    """Whether this item is one of the turn's own lines in the log.

    A call always is. What the agent said is, when there is something it said:
    a host opens the item before the first token arrives, and a marker with
    nothing after it is a line that tells a reader less than no line at all.
    """
    if item.kind == "tool-activity":
        return True
    if is_steered(item):
        return True
    return item.kind == "assistant-message" and bool(item.text)


def _log_line(
    item: Item, *, escape: Callable[[str], str], compact: bool = False
) -> str:
    """One item as the single line the log gives it.

    What the agent said is folded onto one line like everything else in here,
    its own paragraph breaks removed: a sentence spread over four lines is
    indistinguishable from four things having happened.

    A tool call's input and output follow its line, up to `_LOG_TOOL_DETAIL`,
    and say when they were cut. `compact` keeps one clipped line of them, for
    where the whole would not fit the room the log has left.
    """
    if item.kind == "user-message":
        text = _fit(" ".join((item.text or "").split()), _LOG_SAID_TEXT, escape=escape)
        return f"{STEERED_MARKER}: {text or '(attachment)'}"
    if item.kind == "assistant-message":
        said = _fit(" ".join((item.text or "").split()), _LOG_SAID_TEXT, escape=escape)
        return f"{SAID_MARKER} {said}"
    title = _fit(item.title, _LOG_TITLE, escape=escape) if item.title else _LOG_UNTITLED
    marker = (
        "Subagent" if item.kind == "tool-activity" and item.subagent else _TOOL_MARKER
    )
    line = f"{marker} {_OUTCOME[item.status]} {title}"
    text = item.text.strip()
    if not text:
        return line
    if compact or ("\n" not in text and len(text) <= _LOG_DETAIL):
        return f"{line} — {_fit(' '.join(text.split()), _LOG_DETAIL, escape=escape)}"
    if len(text) > _LOG_TOOL_DETAIL:
        text = text[: _LOG_TOOL_DETAIL - len(_LOG_CUT_DETAIL)] + _LOG_CUT_DETAIL
    first, *rest = escape(text).split("\n")
    return "\n".join(
        [f"{line} — {first}", *(f"{_LOG_DETAIL_INDENT}{each}" for each in rest)]
    )


def activity_log(
    items: list[Item],
    turn: TurnUpsert,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    elapsed_seconds: float | None,
    heading: bool,
) -> str:
    """What a turn did and what it said, one to a line, oldest cut first.

    `turn_status` is the line that sits beside a running turn and says what it
    is doing. This is the list behind that line and says what it did. Slack
    already posts the same list into the conversation as a message of its own,
    so a platform drawing it somewhere narrower is deciding where it is read,
    not what is in it.

    The agent's own prose is interleaved in the order the session produced it,
    rather than gathered at one end, because the order is the point: a sentence
    is usually about the calls either side of it. It is here and not in the
    status because it is the half a reader does not need — most of what an
    agent says beside its work is said again, better, in the reply it posts —
    and because the reply is what the room gets unprompted. This costs a reader
    nothing until they ask for it.

    The cut is at the front because the newest end is what a reader came for,
    and it says how many it took: a log that quietly showed its tail reads as
    a turn that only made those calls.

    `heading` says whether the log has to name the turn it belongs to. It does
    wherever it is read apart from that turn's own message; a caller declining
    it is saying the status directly above already names the turn.
    """
    head = None
    if heading:
        head = markup.bold(
            turn_state(items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds)
        )

    shown = [item for item in items if in_activity_log(item)]
    if not shown:
        nothing = _LOG_EMPTY if turn.status in TURN_ENDED else _LOG_EMPTY_YET
        return _truncate(nothing if head is None else f"{head}\n{nothing}", limit)

    spent = 0
    if head is not None:
        head = _truncate(head, limit)
        spent = len(head)
    lines: list[str] = []
    omitted = 0
    for position, item in enumerate(reversed(shown), start=1):
        line = _log_line(item, escape=escape, compact=False)
        if spent + len(line) + 1 > limit:
            line = _log_line(item, escape=escape, compact=True)
        if spent + len(line) + 1 > limit:
            omitted = len(shown) - position + 1
            break
        lines.append(line)
        spent += len(line) + 1
    if omitted:
        # The note is paid for out of the calls, not out of what is left over:
        # a log that ran out of room for the line saying so is a log claiming
        # the turn made only the calls it had room to print.
        note = _LOG_CUT.format(left=omitted)
        while lines and spent + len(note) + 1 > limit:
            spent -= len(lines.pop()) + 1
            omitted += 1
            note = _LOG_CUT.format(left=omitted)
        if spent + len(note) + 1 <= limit:
            lines.append(note)
    lines.reverse()
    return "\n".join(lines if head is None else [head, *lines])


def request_summary(
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None = None,
    unavailable_reason: str | None = None,
) -> str:
    """`render_request`, for a platform whose drawing is the whole of the card.

    A platform with no controls of its own has nothing to do with the rest of
    the result: the body already says how to answer, or says it cannot be
    answered here. Nothing else carries the options either, which is why the
    body here always prints them.
    """
    return render_request(
        request,
        reference,
        escape=escape,
        limit=limit,
        markup=markup,
        responder=responder,
        unavailable_reason=unavailable_reason,
        control_label_limit=None,
        tick_menu=False,
    ).text


def render_request(
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
    unavailable_reason: str | None,
    control_label_limit: int | None,
    tick_menu: bool,
) -> Drawn:
    """The text form of a request: the question, the options, and how to answer.

    `tick_menu` says the platform draws a list to tick beside a question that
    takes several options (`offered_picks`), so the footer points at it.

    The same function serves the first post and every edit after it, because
    the card is one message edited in place and the state it is in is the whole
    of what changes. An open request offers its numbered options and says what
    to type; a settled one drops them and says what became of it, because a
    form still asking a settled question is a form asking for an answer that
    cannot land.

    The footer always survives the budget. Everything above it can be cut —
    with the count and a route to the whole of it said out loud — but the line
    telling a reader how to answer is the one line the message exists for.

    `responder` names whoever is answering or answered, in the platform's own
    syntax, and is not escaped: the adapter resolved it from an id Switch
    holds. Without one the card falls back to the Switch identity, which is
    correct but not a name anybody in the channel recognises.

    `control_label_limit` is how much of an option's label a control beside
    this card will show, or None where the platform draws no controls. Where a
    control carries the whole of an option, the body stops repeating it: the
    same choices printed under the buttons offering them are the screen the
    instruction needed, on the platform where the screen is a phone. What a
    control cannot show — a label too long for a button, a scope the button
    has no room for — keeps its line, so no option is ever only half visible.

    `unavailable_reason` replaces the instruction rather than joining it. It
    exists for a card that cannot be answered where it is showing, and leaving
    "Reply with `R42 1`" underneath would invite exactly the answer that is
    about to be refused.

    A form that does not fit refuses the same way, and for the same reason.
    An instruction to answer by number under options a reader can only see
    part of invites the wrong number: the form drops the instruction, says it
    is too long, and names Console. Only an instruction is replaced this way
    — a card that already says why it cannot be answered says it better than
    this would.

    Whether it came to that is the other half of the result. It is decided
    here, from the same facts that decide the footer, so a platform drawing
    controls beside the body does not have to work it out a second way — and
    cannot come to a different answer than the words under its own buttons.
    """
    content = request.content
    buttons = control_label_limit is not None and bool(offered_controls(request))
    if isinstance(content, ApprovalContent):
        head, body, footer, invites_answer = _approval_form(
            request,
            content,
            reference,
            escape=escape,
            limit=limit,
            markup=markup,
            responder=responder,
            control_label_limit=control_label_limit,
            buttons=buttons,
        )
    else:
        head, body, footer, invites_answer = _questions_form(
            request,
            content,
            reference,
            escape=escape,
            limit=limit,
            markup=markup,
            responder=responder,
            buttons=buttons,
            menu=tick_menu and bool(offered_picks(request)),
        )
    if unavailable_reason and request.state in {"open", "submitting"}:
        body = []
        footer = _fit(unavailable_reason, max(1, limit // 3), escape=escape)
        invites_answer = False
    text, cut = _compose(
        head,
        body,
        footer,
        limit=limit,
        if_cut=_too_big(request, reference, escape=escape, limit=limit, markup=markup)
        if invites_answer
        else footer,
    )
    return Drawn(text=text, answerable=invites_answer and not cut)


def request_record(
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
) -> str:
    """A settled request as one line: what became of it, who decided, and which
    card it was.

    For a platform that edits a card down once nothing on it can be pressed,
    instead of keeping the whole form or taking the message away. The question
    and its options have done their work by then; what a reader scrolling past
    needs is the outcome, and an empty space where a card was tells them
    nothing. Words lead, so the line says the same thing wherever an emoji
    would not.

    `responder` is the platform handle of whoever answered, as for
    `render_request`. It exists only for an answer given on this very
    platform, so it stands alone here: "from Discord" on Discord adds nothing.
    An answer given anywhere else names the Switch identity and where it came
    from, so a card answered in Console still reads as answered by somebody.

    The handle stays on the line because the notices about a card name it, and
    a reader told that their answer to `A3` did not land should be able to find
    what became of `A3`.
    """
    if request.state not in ("resolved", "closed"):
        raise ValueError(
            f"Request {request.request_id} is {request.state}, so it has no "
            "outcome to record."
        )
    settled = request.result
    outcome = settled.outcome if settled else None
    if outcome is not None and outcome in CLOSED:
        said = CLOSED[outcome].rstrip(".")
    elif request.state == "closed":
        said = (
            "Closed without being answered"
            if outcome is None
            else (
                "Closed, though the host called it "
                f"{_fit(outcome, _share(limit, 150, 8), escape=escape)}"
            )
        )
    else:
        said = _decision(request, escape=escape, limit=limit, responder=responder)
    handle = markup.code(markup.literal(escape)(reference.handle))
    return _truncate(f"{said} · request {handle}", limit)


# What a resolved approval did, by the decision of the option chosen. `cancel`
# stops the operation rather than answering it, so it is not called a refusal.
_DECIDED = {
    "accept": "Approved",
    "acceptForSession": "Approved",
    "decline": "Declined",
    "cancel": "Stopped",
}


def _decision(
    request: SnapshotRequest,
    *,
    escape: Callable[[str], str],
    limit: int,
    responder: str | None,
) -> str:
    """`request_record`'s words for an answered request."""
    by = ""
    if request.decided_by is not None:
        who = responder or _actor(
            request.decided_by, responder=None, limit=limit, escape=escape
        )
        by = f" by {who}"
    settled = request.result
    result = settled.result if settled else None
    content = request.content
    if isinstance(content, ApprovalContent):
        outcome = _chosen(request, content, escape=escape, limit=limit)
        if outcome is None:
            return f"Answered{by}"
        chosen = next(
            (
                option
                for option in content.options
                if isinstance(result, ApprovalResult)
                and option.option_id == result.option_id
            ),
            None,
        )
        verb = _DECIDED[chosen.decision] if chosen else "Answered"
        return f"{verb}{by} · {outcome.label}{outcome.scope}"
    if (
        isinstance(result, QuestionsResult)
        and len(content.questions) == 1
        and len(result.answers) == 1
    ):
        answer = result.answers[0]
        labels = {
            option.option_id: option.label for option in content.questions[0].options
        }
        chosen_labels = [labels.get(x, x) for x in answer.selected_option_ids]
        if answer.custom_text:
            chosen_labels.append(f"“{answer.custom_text}”")
        if chosen_labels:
            said = " ".join(", ".join(chosen_labels).split())
            return f"Answered{by} · {_fit(said, _share(limit, 150, 8), escape=escape)}"
    return f"Answered{by}"


def _approval_form(
    request: SnapshotRequest,
    content: ApprovalContent,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
    control_label_limit: int | None,
    buttons: bool,
) -> tuple[list[str], list[str], str, bool]:
    fit = _Faithful(escape)
    literal = markup.literal(escape)
    handle = literal(reference.handle)
    outcome = (
        _chosen(request, content, escape=escape, limit=limit)
        if request.state == "resolved"
        else None
    )
    heading = outcome.label if outcome else _HEADINGS[request.state]
    head = [f"{markup.bold(heading)} · request {markup.code(handle)}"]
    head.append(fit(content.title, _share(limit, 1500, 3)))
    if content.detail:
        # A command spanning lines is left as prose: a code span is one line,
        # and the alternative is a fenced block nothing else on the card uses.
        multiline = "\n" in content.detail
        detail = fit(
            content.detail,
            _share(limit, 1200, 4),
            escape=None if multiline else literal,
        )
        head.append(detail if multiline else markup.command(detail))

    body: list[str] = []
    if request.state == "open":
        budget = _label_budget(limit)
        numbered = [
            (option, f"{index}. {fit(option.label, budget)}{_scope(option)}")
            for index, option in enumerate(content.options, start=1)
        ]
        body = [
            line
            for option, line in numbered
            if not _carried(option, control_label_limit)
        ]
    # The one state whose footer is an instruction. `_approval_footer` says
    # why the others are not: nothing to choose, or already answered.
    invites_answer = request.state == "open" and bool(content.options)
    if invites_answer and not fit.whole:
        return (head, body, _TOO_BIG, False)
    return (
        head,
        body,
        _approval_footer(
            request,
            content,
            handle,
            outcome,
            escape=escape,
            limit=limit,
            markup=markup,
            responder=responder,
            buttons=buttons,
        ),
        invites_answer,
    )


def _approval_footer(
    request: SnapshotRequest,
    content: ApprovalContent,
    handle: str,
    outcome: _Chosen | None,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
    buttons: bool,
) -> str:
    if request.state == "open":
        if not content.options:
            return NO_OPTIONS
        if buttons:
            return _press_or_reply(handle, f"{handle} 1", markup)
        # Code spans, because the reader is meant to copy these and quote marks
        # around them are not part of the answer: `"R42 1"` parses as a handle
        # of `"R42`, which resolves to nothing and changes nothing on the card.
        # The grammar strips the backticks the span is drawn from.
        #
        # The handle and the example are both shown because `R42 1` on its own
        # reads as one fixed string to type, and the number in it is the whole
        # decision.
        return (
            f"{markup.reply_with(markup.code(handle))} and your choice, "
            f"e.g. {markup.code(f'{handle} 1')}."
        )
    if request.state == "submitting":
        return _in_flight(request, responder=responder, limit=limit, escape=escape)
    if request.state == "resolved":
        return _approval_answer(
            request, outcome, escape=escape, limit=limit, responder=responder
        )
    return _closed(request, escape=escape, limit=limit, responder=responder)


@dataclass(frozen=True)
class _Chosen:
    """The option a resolved approval settled on, and how far it reaches."""

    label: str
    scope: str


def _chosen(
    request: SnapshotRequest,
    content: ApprovalContent,
    *,
    escape: Callable[[str], str],
    limit: int,
) -> _Chosen | None:
    """What was decided, or None where the host never said.

    The heading and the footer both need this and have to agree: a heading
    naming an outcome over a footer saying none was reported would be the card
    contradicting itself, so it is settled once and passed to both.
    """
    settled = request.result
    result = settled.result if settled else None
    if not isinstance(result, ApprovalResult):
        return None
    chosen = next(
        (option for option in content.options if option.option_id == result.option_id),
        None,
    )
    # An option the content never offered is still named rather than hidden:
    # the id is what the host said, and saying nothing would read as a plain
    # answer to a question that was not the one asked.
    #
    # Folded onto one line first. This label heads the card, and a heading is a
    # line that begins bold and ends in the handle — a newline in the middle of
    # it leaves two lines that are each only half of that, and Discord finds a
    # card again after a restart by looking for exactly that shape.
    named = " ".join((chosen.label if chosen else result.option_id).split())
    return _Chosen(
        label=_fit(named, _share(limit, 150, 8), escape=escape),
        scope=_scope(chosen) if chosen else "",
    )


def _approval_answer(
    request: SnapshotRequest,
    outcome: _Chosen | None,
    *,
    escape: Callable[[str], str],
    limit: int,
    responder: str | None,
) -> str:
    """Who answered, the outcome itself having already been said in the heading."""
    by = _by(request.decided_by, responder=responder, limit=limit, escape=escape)
    if outcome is None:
        return f"Answered{by}, but the host did not say which option was chosen."
    return f"Chosen{by}{outcome.scope}." if by else f"Answered{outcome.scope}."


def _questions_form(
    request: SnapshotRequest,
    content: QuestionsContent,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
    buttons: bool,
    menu: bool,
) -> tuple[list[str], list[str], str, bool]:
    fit = _Faithful(escape)
    handle = markup.literal(escape)(reference.handle)
    head = [
        f"{markup.bold(_QUESTION_HEADINGS[request.state])} · request "
        f"{markup.code(handle)}",
        fit(content.title, _share(limit, 1500, 3)),
    ]

    # A prompt is held as its index into `content.questions` until the rest of
    # the form has been measured, because it is sized from what is left over.
    body: list[str | int] = []
    if request.state == "open":
        budget = _label_budget(limit)
        for position, question in enumerate(content.questions, start=1):
            title = fit(question.title, budget) if question.title else ""
            body.append(
                markup.bold(f"{position}. {title}" if title else f"{position}.")
            )
            if question.prompt:
                body.append(position - 1)
            for index, option in enumerate(question.options, start=1):
                body.append(_option_line(index, option, fit=fit, limit=limit))
    invites_answer = request.state == "open" and unanswerable(content.questions) is None
    if invites_answer and not fit.whole:
        too_big = _too_big(
            request, reference, escape=escape, limit=limit, markup=markup
        )
        return (head, _prompts_dropped(body), too_big, False)
    footer = _questions_footer(
        request,
        content,
        handle,
        escape=escape,
        limit=limit,
        markup=markup,
        responder=responder,
        buttons=buttons,
        menu=menu,
    )
    too_big = _too_big(request, reference, escape=escape, limit=limit, markup=markup)
    reserved = max(len(footer), len(too_big) if invites_answer else 0)
    return (
        head,
        _with_prompts(
            body,
            content.questions,
            room=limit - min(reserved, limit) - _spent(head) - _spent(body),
            limit=limit,
            escape=escape,
        ),
        footer,
        invites_answer,
    )


# How much of each option's label a typed-answer list prints, and the most
# options it lists: past either, the list is no shorter than the card it
# stands in for.
_LISTED_LABEL = 40
_LISTED_OPTIONS = 6


def _too_big(
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
) -> str:
    """What a form that does not fit says instead of asking for a number.

    For one single-choice question, the typed answers themselves, each with
    the start of its label: a short confirm card whose explanation ran long
    can still be answered right here, by someone who can see which number is
    which. Anything else (several questions, a long list, labels that look
    alike once shortened) names Console instead.
    """
    content = request.content
    if not isinstance(content, QuestionsContent) or len(content.questions) != 1:
        return _TOO_BIG
    question = content.questions[0]
    options = question.options
    if question.multi_select or not options or len(options) > _LISTED_OPTIONS:
        return _TOO_BIG
    labels = [_fit(option.label, _LISTED_LABEL, escape=escape) for option in options]
    if len(set(labels)) != len(labels):
        return _TOO_BIG
    handle = markup.literal(escape)(reference.handle)
    answers = " · ".join(
        f"{markup.code(f'{handle} {index}')} {label}"
        for index, label in enumerate(labels, start=1)
    )
    listed = (
        f"Too long to show in full here. Reply with one of: {answers}. "
        f"Or {_CONSOLE[0].lower()}{_CONSOLE[1:]} to read it all."
    )
    return listed if len(listed) <= limit // 2 else _TOO_BIG


def _spent(lines: list[str] | list[str | int]) -> int:
    """What the fixed lines of a form cost, each with its newline."""
    return sum(len(line) + 1 for line in lines if isinstance(line, str))


def _prompts_dropped(body: list[str | int]) -> list[str]:
    return [line for line in body if isinstance(line, str)]


def _with_prompts(
    body: list[str | int],
    questions: list[Question],
    *,
    room: int,
    limit: int,
    escape: Callable[[str], str],
) -> list[str]:
    """The body with each question's prompt in its place, sized to what is left.

    A prompt is explanation, not a choice: the title says what is asked and
    the options are what a reader picks between, and those are held whole or
    the form stops asking for an answer. A prompt is cut to the room left over
    once everything else is measured instead, the way Slack's card cuts it, so
    a long explanation costs some of its own words rather than the buttons and
    the typed answer under it. The room is shared out in order, so a short
    prompt keeps all of itself and hands what it did not need to the next.
    """
    prompts = [line for line in body if isinstance(line, int)]
    left = len(prompts)
    shown: list[str] = []
    for line in body:
        if isinstance(line, str):
            shown.append(line)
            continue
        share = min(_share(limit, 800, 1), (room - left) // left) if room > left else 0
        left -= 1
        if share < _PROMPT_FLOOR:
            continue
        prompt = _fit(questions[line].prompt, share, escape=escape)
        shown.append(prompt)
        room -= len(prompt) + 1
    return shown


def _option_line(
    index: int,
    option: QuestionOption,
    *,
    fit: _Faithful,
    limit: int,
) -> str:
    """One numbered choice, label and the description that distinguishes it.

    The description gets the same budget as the label, because it is doing the
    same job: two options can share a label and differ only in the description
    under it, and clipping that is clipping the difference the reader is being
    asked to choose on.
    """
    line = f"{index}. {fit(option.label, _label_budget(limit))}"
    if option.description:
        line += f" — {fit(option.description, _label_budget(limit))}"
    return line


def _questions_footer(
    request: SnapshotRequest,
    content: QuestionsContent,
    handle: str,
    *,
    escape: Callable[[str], str],
    limit: int,
    markup: Markup,
    responder: str | None,
    buttons: bool,
    menu: bool,
) -> str:
    if request.state == "open":
        stuck = unanswerable(content.questions)
        if stuck is not None:
            return stuck
        if menu:
            return _tick_or_reply(handle, _example(handle, content.questions), markup)
        if buttons:
            return _press_or_reply(handle, _example(handle, content.questions), markup)
        example = markup.code(_example(handle, content.questions))
        start = markup.reply_with(markup.code(handle))
        if len(content.questions) > 1:
            return (
                f"{start} and your answers, e.g. {example} "
                "— every question needs an answer."
            )
        return f"{start} and your answer, e.g. {example}."
    if request.state == "submitting":
        return _in_flight(request, responder=responder, limit=limit, escape=escape)
    if request.state == "resolved":
        return _questions_answer(
            request, content, escape=escape, limit=limit, responder=responder
        )
    return _closed(request, escape=escape, limit=limit, responder=responder)


def _press_or_reply(handle: str, example: str, markup: Markup) -> str:
    """The instruction under a card whose options are on its buttons.

    Pressing comes first because the buttons are what the reader is looking
    at, and the options they carry are no longer printed as numbered lines. The
    typed form is for a client that does not draw them, so it is said in terms
    of what is on the screen: every platform that draws these buttons puts the
    option's number on each one.
    """
    reply = markup.reply_with(markup.code(handle))
    return (
        f"Press a button, or {reply[:1].lower()}{reply[1:]} and the button's "
        f"number, e.g. {markup.code(example)}."
    )


def _tick_or_reply(handle: str, example: str, markup: Markup) -> str:
    """The instruction under a question whose options are also a list to tick."""
    reply = markup.reply_with(markup.code(handle))
    return (
        f"Pick all that apply from the menu, or {reply[:1].lower()}{reply[1:]} "
        f"and their numbers, e.g. {markup.code(example)}."
    )


def _example(handle: str, questions: list[Question]) -> str:
    """What answering this form actually looks like, typed out.

    Built from the form rather than fixed, because the shapes need different
    things said: one question takes a number on its own, several need saying
    which is which, and a question with nothing to number is answered in words.
    Only ever called for a form that has questions and every one of which can
    be answered, so there is always something for each part to say.
    """
    values = [example_value(question) for question in questions]
    if len(values) == 1:
        return f"{handle} {values[0]}"
    return f"{handle} " + "; ".join(
        f"q{position}={value}" for position, value in enumerate(values, start=1)
    )


def _questions_answer(
    request: SnapshotRequest,
    content: QuestionsContent,
    *,
    escape: Callable[[str], str],
    limit: int,
    responder: str | None,
) -> str:
    settled = request.result
    result = settled.result if settled else None
    by = _by(request.decided_by, responder=responder, limit=limit, escape=escape)
    # An empty `answers` is as legal as a missing result and says as little:
    # neither reader gives the list a minimum length, and a card settled from
    # the console or by a host that answers nothing lands here.
    if not isinstance(result, QuestionsResult) or not result.answers:
        return f"Answered{by}, but the host did not say what was chosen."
    labels = {
        option.option_id: option.label
        for question in content.questions
        for option in question.options
    }
    titles = {question.question_id: question.title for question in content.questions}

    # Budgeted on the escaped text and one whole answer at a time. Cutting the
    # joined string afterwards can land the cut inside whatever the escape
    # produced and show the reader half of it.
    label_budget = _share(limit, 150, 8)
    room = _share(limit, 1800, 3)
    said: list[str] = []
    spent = 0
    for position, answer in enumerate(result.answers, start=1):
        chosen = [
            _fit(labels.get(x, x), label_budget, escape=escape)
            for x in answer.selected_option_ids
        ]
        if answer.custom_text:
            chosen.append(f"“{_fit(answer.custom_text, label_budget, escape=escape)}”")
        title = _fit(
            titles.get(answer.question_id, answer.question_id),
            label_budget,
            escape=escape,
        )
        part = f"{title}: {', '.join(chosen) if chosen else 'nothing'}"
        if spent + len(part) + 2 > room:
            said.append(f"…and {len(result.answers) - position + 1} more")
            break
        said.append(part)
        spent += len(part) + 2
    answered = "; ".join(said)
    return f"{answered} — answered{by}." if by else f"{answered}."


def _in_flight(
    request: SnapshotRequest,
    *,
    responder: str | None,
    limit: int,
    escape: Callable[[str], str],
) -> str:
    if request.decided_by is None:
        return "An answer is on its way."
    actor = _actor(request.decided_by, responder=responder, limit=limit, escape=escape)
    return f"Answering: {actor}."


def _closed(
    request: SnapshotRequest,
    *,
    escape: Callable[[str], str],
    limit: int,
    responder: str | None,
) -> str:
    settled = request.result
    if settled is None:
        return "Closed without being answered."
    # A closed request reporting `answered` contradicts itself. Say both rather
    # than pick one, and never the word that would read as a decision.
    summary = CLOSED.get(
        settled.outcome,
        (
            "Closed, though the host called it "
            f"{_fit(settled.outcome, _share(limit, 150, 8), escape=escape)}."
        ),
    )
    if request.decided_by is not None:
        actor = _actor(
            request.decided_by, responder=responder, limit=limit, escape=escape
        )
        summary += f" Decided by {actor}."
    return summary


def _by(
    decided_by: DecidedBy | None,
    *,
    responder: str | None,
    limit: int,
    escape: Callable[[str], str],
) -> str:
    if decided_by is None:
        return ""
    actor = _actor(decided_by, responder=responder, limit=limit, escape=escape)
    return f" by {actor}"


def _actor(
    decided_by: DecidedBy,
    *,
    responder: str | None,
    limit: int,
    escape: Callable[[str], str],
) -> str:
    """Who answered, named the way the channel knows them where that is known.

    `responder` is the platform handle the adapter resolved for this decision;
    it only exists when the answer was given on this very platform, so where
    there is none the Switch identity is the only true thing to say.
    """
    where = surface_label(decided_by.surface)
    if responder:
        return f"{responder} from {where}"
    return f"{_fit(decided_by.actor_id, _share(limit, 200, 8), escape=escape)} from {where}"


def _compose(
    head: list[str], body: list[str], footer: str, *, limit: int, if_cut: str
) -> tuple[str, bool]:
    """Head, as much of the body as fits, then the footer — and whether it cut.

    The body is what gets dropped because it is the part a reader can recover
    elsewhere: an option they cannot see is still an option, and the notice
    says how many are missing. The footer is not recoverable that way — it is
    the instruction for answering *here* — so it is measured first and the
    rest is spent around it.

    A body that had to be cut changes what the footer can honestly say, which
    is what `if_cut` is: answering by number means answering the numbers on
    the screen, and some of them are not. Both footers are measured, so the
    one that ends up being used is the one there was room for and the choice
    between them cannot change how much body fits.
    """
    footer = _truncate(footer, limit)
    if_cut = _truncate(if_cut, limit)
    spent = max(len(footer), len(if_cut))
    lines: list[str] = []
    for line in head:
        if spent + len(line) + 1 > limit:
            break
        lines.append(line)
        spent += len(line) + 1

    shown: list[str] = []
    for line in body:
        if spent + len(line) + 1 > limit:
            break
        shown.append(line)
        spent += len(line) + 1
    # A head line that did not fit is dropped silently — there is no count to
    # report for a title — but it is still the form failing to show itself,
    # and `if_cut` is as much the answer for that as for a dropped option.
    cut = len(shown) < len(body) or len(lines) < len(head)
    if len(shown) < len(body):
        notice = _CUT.format(left=len(body) - len(shown))
        while shown and spent + len(notice) + 1 > limit:
            spent -= len(shown.pop()) + 1
            notice = _CUT.format(left=len(body) - len(shown))
        if spent + len(notice) + 1 <= limit:
            shown.append(notice)
    return "\n".join([*lines, *shown, if_cut if cut else footer]), cut


def _mentioned(mention: str | None, body: str) -> str:
    return f"{mention} {body}" if mention else body


def _room(limit: int, mention: str | None) -> int:
    return max(1, limit - (len(mention) + 1 if mention else 0))


def _label_budget(limit: int) -> int:
    """How much room a thing a reader picks between gets.

    Generous where the short ceilings elsewhere are not, because this is the
    text the choice is made on: a permission label is routinely a whole
    command line, and two options that differ only past a short ceiling render
    as the same choice under two numbers. What the message can hold still
    bounds it — and a label that does not fit even this stops the card
    inviting an answer at all, rather than being quietly shortened into one.
    """
    return _share(limit, 1500, 3)


class _Faithful:
    """`_fit`, remembering whether it ever had to cut.

    Every piece of a form a reader decides on goes through one of these, so
    "did this show itself whole" is answered by the fitting itself rather than
    by a second set of checks kept in step with it by hand. That pairing is
    the point: a budget added later without a matching check is how a form
    comes to clip the sentence naming a second operation and still ask for a
    number.

    Whole means every one of them fitted. A title cut short is as good a
    reason not to invite an answer as an option cut short — the reader is
    choosing on what is in front of them, and a question they can only see
    part of is not one a number answers.
    """

    def __init__(self, escape: Callable[[str], str]) -> None:
        self._escape = escape
        self.whole = True

    def __call__(
        self, text: str, limit: int, escape: Callable[[str], str] | None = None
    ) -> str:
        """`escape` overrides the prose one for text bound somewhere else.

        A command is measured and cut as the code span will actually carry it.
        Fitting it as prose would budget for backslashes the reader never sees
        and cut the command short to make room for them.
        """
        spell = escape or self._escape
        self.whole = self.whole and len(spell(text)) <= limit
        return _fit(text, limit, escape=spell)


def _scope(option: ApprovalOption) -> str:
    """How far an approval reaches, where the label has not already said.

    The same wording the answered card uses, on the form itself: two options
    can be labelled the same and mean "this once" and "from now on", and a
    reader choosing between them by number needs the difference said.

    A label that already says it is left to say it. "Allow for this session
    (applies for the rest of this session)" is one fact twice, and the second
    copy is the longest line on the card — on a phone, the thing that pushes
    the question off the screen.

    Only a label Switch recognises whole earns that, and anything else keeps
    the suffix. Silence about reach ("Run the tests") and an overstatement of
    it ("Always allow", which does not outlive the session) both need the line
    for the same reason: a reader choosing by number is choosing on what is
    printed beside the number.
    """
    if option.decision != "acceptForSession":
        return ""
    normalised = " ".join(option.label.split()).casefold().rstrip(".")
    return "" if normalised in _LABELS_STATING_THE_SESSION else _FOR_SESSION


def _carried(option: ApprovalOption, control_label_limit: int | None) -> bool:
    """Whether a control beside the card already shows the whole of this option.

    An option a reader can press, spelled out again underneath, is the same
    choice twice — and on a phone the second copy is what pushes the rest of
    the card off the screen. It is only the same choice if the control shows
    all of it, which is two things: a label short enough that the button did
    not have to cut it, and nothing said beside the label that a button has no
    room for. A scope is exactly that, so an option whose reach the label left
    unsaid keeps its line while the ones a button says in full lose theirs.

    Every line is fitted before this is asked, kept or not. A label too long
    for the card is a form that cannot honestly ask for a number, and that is
    as true of a label on a button as of one in the body.

    None where the platform draws no controls, which is most of them: nothing
    but the body is carrying the choices there.
    """
    if control_label_limit is None or _scope(option):
        return False
    return len(option.label.strip()) <= control_label_limit


def _share(limit: int, most: int, denominator: int) -> int:
    """One value's budget: `most` characters, or a share of a tighter limit.

    The fixed ceilings are `slack.py`'s, so a value is cut to the same length
    on either platform wherever the platform's own limit leaves room for it.
    The share is what keeps a small `limit` from being spent entirely on the
    first value that reaches it — and `_compose` still bounds the whole
    message afterwards, so this is about fairness between values rather than
    about the message fitting.
    """
    return max(1, min(most, limit // denominator))


def _truncate(text: str, limit: int) -> str:
    """The start of `text` that fits `limit`, saying so if it had to cut.

    For text that needs no escaping — the state line is ours, never host
    text, so there is nothing here an escape could expand past `limit`.
    """
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1].rstrip() + "…"


def _fit(text: str, limit: int, *, escape: Callable[[str], str]) -> str:
    """Escape `text` and keep the result inside `limit`.

    The cut is made on the source, never on the escaped form: slicing after
    escaping can leave half of whatever the escape produced behind — an
    entity, a zero-width space with nothing either side of it to protect.
    Escaping is assumed only to lengthen a string, the same assumption
    `slack.py`'s own `_fit` makes, so the longest prefix that still fits after
    escaping can be found on the source and escaped whole.
    """
    escaped = escape(text)
    if len(escaped) <= limit:
        return escaped
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(escape(text[:middle])) + 1 <= limit:
            low = middle
        else:
            high = middle - 1
    return escape(text[:low]) + "…"
