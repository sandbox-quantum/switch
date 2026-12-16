"""A request, as Slack shows it.

An approval is a decision someone has to make, so it goes in the channel root
where a person will see it, with a button per option. It also carries the text
form of the same question: a card can fail to render, a person can be on a
client that will not press buttons, and the contract requires every bridge to
accept an explicit text answer as well as a control.

The card renders whatever state the request is currently in, so the same
function serves the first post and every edit after it. Buttons appear only
while the request is open: once an answer is in flight or the request has
settled, offering one invites a press that cannot land.

A title, a detail and an option label are all written by whatever asked for the
approval, so every one of them is escaped before it reaches somewhere Slack
parses mrkdwn — which is both the section text and the message's own `text`.
Button labels are `plain_text`, which Slack does not parse, and escaping one
would put the entity in front of the reader instead of the character.

They are also unbounded, and Slack's block limits are not: a title long enough
to push a section past 3000 characters is rejected, and it takes the whole post
with it rather than just the value that caused it. Every agent-supplied value
therefore has a budget here, and the budgets are set so that no combination of
them can reach a limit.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html import unescape
from typing import Any

from switch_core.bridges.collaboration.slack.mrkdwn import escape_mrkdwn, plain_text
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
    ANSWER_ACTION,
    CLOSED,
    INTERRUPT_ACTION,
    INTERRUPT_LABEL,
    INTERRUPT_QUEUED_NOTE,
    NO_OPTIONS,
    PICKS_ACTION,
    STEERED_MARKER,
    WATCHED_CLOCK,
    RequestReference,
    clock_reading,
    example_value,
    format_clock,
    is_steered,
    surface_label,
    turn_state,
    unanswerable,
)
from .neutral import SAID_MARKER, in_activity_log
from .subagents import (
    background_is_working,
    background_jobs,
    background_subagents,
    background_work,
    is_subagent,
    is_tool_call,
    subagent_lines,
    subagent_state,
)

# Slack's own limits. Exceeding one is rejected at the API, so it is caught here
# where the offending value can still be named.
_MAX_ACTION_ID = 255
_MAX_BUTTON_TEXT = 75
_MAX_VALUE = 2000
_MAX_ELEMENTS = 25
# Slack draws at most ten options in one group of checkboxes.
_MAX_CHECKBOXES = 10
# The checkboxes themselves. Slack reports each tick under this id; the bridge
# waits for the send button and reads the ticks from the press's state.
TICKS_ACTION = "switch:request-ticks"
SEND_TICKS_LABEL = "Submit"

# Budgets for the values this renderer does not control. A title and a detail
# share one section with a heading and a few characters of framing, so they are
# set to leave the section comfortably short of Slack's 3000 characters however
# both are spent: 1500 + 1200 + a heading under 30 leaves room to spare.
_MAX_TITLE = 1500
_MAX_DETAIL = 1200
# A label appears once per option in the text form and once in the footer of a
# settled card. Twenty-five of them at this length still leave that text far
# short of what Slack accepts for a message body. It also bounds the pieces of
# a settled form's footer — a question's title, and what was written in answer
# to it — which play the same part in that sentence as a label does.
_MAX_LABEL = 150
# Who answered. A Switch identity rather than anything an agent writes, but the
# footer's arithmetic should not depend on that staying true.
_MAX_ACTOR = 200

# A question's own budgets. Each question is its own section, so these bound
# one section between them rather than the message: a title, a prompt and the
# option lines that fit in what is left of `_MAX_SECTION`.
_MAX_QUESTION_TITLE = 150
_MAX_PROMPT = 800
_MAX_DESCRIPTION = 200
# The settled footer names every question and what was said to it, and both are
# agent-supplied. A context block takes 3000 characters, and this is measured on
# the escaped text, so what is left covers the actor and the framing.
_MAX_ANSWERED = 1800
_MAX_SECTION = 2800
# Blocks per message are capped at 50 and a form needs one each plus framing.
# A card asking more questions than this is not a card, so it is refused rather
# than posted with questions missing: every question has to be answered, and
# one that was never shown cannot be.
_MAX_QUESTIONS = 20

# A turn's own budgets. A message is a section of its own, and the section is
# what has to fit: quoting costs two characters a line on top of the text, so
# the quoted form is measured rather than the text it was built from. The tool
# log is one context block, which takes the same 3000 a section does.
_MAX_MESSAGE = 2400
_MAX_ACTIVITY_TITLE = 200
_MAX_ACTIVITY_DETAIL = 120
_MAX_ACTIVITY = 2800
# Blocks per message are capped at 50, and a long turn is cut rather than
# refused: unlike a form, a turn showing some of itself is still worth reading,
# and unlike a form there is nothing here anyone has to answer.
_MAX_MESSAGES = 20
_MAX_ACTIVITY_LINES = 12

# A `plan` block draws the tool log itself: one collapsed header with a card
# per step inside it, expanded by whoever wants the steps. That is the
# disclosure the context block was only ever standing in for, and unlike a
# stream it is an ordinary message block — so it goes wherever the turn goes,
# in the thread under the prompt that started it.
#
# Slack caps a plan at 50 tasks and rejects the block over it, taking the whole
# post with it, so a long turn keeps its newest end and the header says what it
# dropped. The per-task budgets are ours: nothing here is near a documented
# limit, and a card is read at a glance.
_MAX_PLAN_TASKS = 50
# What a section spends on the turn, the remaining row being the session card.
_MAX_PLAN_TITLE = 150
_MAX_PLAN_TASK_TITLE = 200
_MAX_PLAN_TASK_DETAILS = 200
# Prose gets more room than a tool result because it is read rather than
# scanned, and because a card's detail is the one part of this block Slack will
# expand on request.
#
# Where the ceiling is, observed against a real workspace because Slack
# documents none of it. A streamed turn draws up to two fifty-card pages into
# one message, and a hundred cards of ASCII detail were pushed at it two ways:
# sent as one append it took 2,180 characters a card, 257,715 bytes, and refused
# 2,181; delivered a chunk at a time, the way a turn that is still running
# arrives, it took 2,179 and refused 2,180. So the binding figure is the second,
# 257,615 bytes — and the two arms landing 100 bytes apart say the ceiling is on
# what the message now holds rather than on how much was sent to build it.
#
# That is a boundary someone watched, not a published contract: it sits near
# 256 KiB, and nothing says it is exactly that or that it will hold. The unit is
# bytes on the wire rather than characters, because the payload is serialised
# with `ensure_ascii=True` — a non-ASCII character leaves as a six-byte
# `\uXXXX` escape, so the same message would tolerate only about 200 characters
# a card in Japanese.
#
# Why this number is not sized against that worst case: it does not occur. Over
# 445 real turns the largest message reached a tenth of the ceiling, and
# removing this cap altogether left that figure unchanged, because no turn has
# both many cards and long remarks. 3,000 truncated none of the 1,625 remarks
# measured, where 750 truncated a tenth of them. A turn unlike any of those is
# still possible, and the thing that would catch it is a check on the assembled
# message rather than a smaller number here.
_MAX_SAID_DETAILS = 3000
# That check's budgets: what a whole drawn message may weigh. This is the bound
# the per-card numbers cannot enforce between them, because how many cards carry
# a detail is not known until a turn is drawn. A hundred cards at 3,000 is
# 300,000 characters, and nearly two million bytes of it in Japanese — no
# per-card budget both leaves prose room to breathe and holds that, so the worst
# case is caught on the assembled message instead.
#
# Two numbers because the two paths refuse differently, and both are boundaries
# someone watched rather than published contracts. A stream grown a chunk at a
# time took a hundred cards at 257,615 bytes and refused a hundred bytes more
# with `msg_too_long`; an ordinary post took fifty cards of 4,743 characters
# each and refused the message above that with `msg_blocks_too_long`. Each
# budget sits under its measurement, which buys room for the request envelope
# weighed nowhere here — channel, timestamp, chunk wrappers — and for Slack
# tightening a limit it never published in the first place.
_MAX_STREAM_BYTES = 250_000
_MAX_POST_BYTES = 220_000
# How far a detail is pulled back when the assembled message is too big, in
# order. The last step is small rather than absent: a card that quietly lost its
# expansion looks exactly like a remark that never had more to say.
_DETAIL_RETREAT = (1500, 750, 300, 120)
# A local display budget, not a claimed Slack rich_text protocol limit.
# Preserve the decision/answer before spending the remainder on context.
_MAX_RESOLVED_DETAILS = 2800
# `chat.postMessage` takes 40,000 characters of `text`, and twenty messages each
# inside their own budget is more than that, so the fallback is bounded as a
# whole as well as a message at a time.
_MAX_TEXT = 39000

_MAX_TASK_ID = 64

# What a cut detail ends with. Words the reader will not get to see are worth a
# few characters saying so, in language no agent would have written itself.
_TRUNCATED = " […truncated]"

# The blocks a stream draws itself in, top to bottom. Slack fixes a block at the
# position it was first written and has no call that moves or removes one, so
# which slot is above which is decided by the order the ids are first used and
# cannot be changed afterwards. The ids say nothing about what they hold,
# because two different things hold each of them over a turn's life.
#
# Sections fill the slots from the top and the stop control takes the next one
# down, so a turn growing a section writes that section over the slot the
# control was in and creates a fresh control below it. The control is then
# always the newest block and so always the last, which on a message whose
# blocks cannot move is the only way to keep it under the steps. Nothing has to
# remember where it got to: the slot is a function of how many section blocks
# the turn has, which the turn itself says.
#
# Four of them, because three section blocks is the most a turn draws and the
# control sits under the last. Slot 0 is the one that carries the line saying
# what is no longer shown, which has to be above every section and so has to be
# created before any of them: it starts as the first page of steps and becomes
# that line when there is finally something to disclose.
#
# The names are history and describe nothing. They are the ids a stream drew
# before the control was handed down, in the order that code physically created
# them: one section made `switch-steps-top` and put the control under it in
# `switch-interrupt`, and only a second section made `switch-steps-middle` —
# below the control, which is the fault this ordering exists to fix. Keeping
# them in that order is what lets a message opened by the old code be repaired
# instead of doubled. Every block such a message holds is a slot this draw
# writes to, in the position it already occupies, so an adopted stream upgrades
# in place. Fresh names would address nothing Slack is holding, and since no
# call removes a block, the old sections would stay on screen under a second
# copy of themselves with a live-looking stop button stranded between them.
STREAM_SLOTS = (
    "switch-steps-top",
    "switch-interrupt",
    "switch-steps-middle",
    "switch-steps-bottom",
)

# The first card of every section. The same id in both sections is deliberate
# and Slack takes it.
_SESSION_CARD = "switch-session"

# Slack's three task states against the contract's four. `declined` is not an
# error — the call did what it was told, and what it was told was no — but
# Slack has nowhere else to put it, so the status says only that the step is
# over and the glyph the fallback already uses carries which of the two it was.
_TASK_STATUS = {
    "in-progress": "in_progress",
    "completed": "complete",
    "failed": "error",
    "declined": "error",
}

# What a card draws in its own glyph slot. Not an emoji field: Slack takes a
# closed set of 54 names here and refuses anything outside it — `bolt`, `wrench`
# and `terminal` are all rejected as invalid enum values — so these two are
# chosen from what exists rather than from what a speech bubble or a shell
# prompt would ideally be.
_SAID_ICON = "comment"
_TOOL_ICON = "code"
# The cards that hold the background work and what is done.
_BACKGROUND_CARD = "switch-background"
_DONE_CARD = "switch-done"
# The most entries a card lists, and how long each line runs.
_MAX_LISTED = 30
_MAX_LIST_LINE = 160
# A call that started another agent, so a subagent stands apart from a tool.
_SUBAGENT_ICON = "bot"

_DANGEROUS = {"decline", "cancel"}

# How a tool call went, in one character, because it is read at a glance and
# down the left edge of a list rather than as a sentence.
_ACTIVITY = {
    "in-progress": "▸",
    "completed": "✓",
    "failed": "✗",
    "declined": "⊘",
}

_HEADINGS = {
    "open": "Permission needed",
    "submitting": "Permission needed",
    "resolved": "Permission answered",
    "closed": "Permission request closed",
}

_QUESTION_HEADINGS = {
    "open": "Questions",
    "submitting": "Questions",
    "resolved": "Questions answered",
    "closed": "Questions closed",
}


@dataclass(frozen=True)
class SlackMessage:
    """A `chat.postMessage` body: blocks, and the text a notification shows."""

    text: str
    blocks: list[dict[str, Any]]


def render_request(
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    responder_external_id: str | None = None,
    responder_name: str | None = None,
    unavailable_reason: str | None = None,
) -> SlackMessage:
    """Whichever card `request` calls for, by the kind of thing it asks.

    The first block always carries the token as its `block_id`, whatever kind
    or state the card is in: `find_request_card` recovers an uncertain
    delivery by scanning a channel's messages for it, and it has only the
    token to look for — the actions block's own `block_id` is keyed by
    request id and only present while the card still offers buttons.
    """
    message = (
        render_questions(request, reference)
        if isinstance(request.content, QuestionsContent)
        else render_approval(request, reference)
    )
    if request.state == "open" and isinstance(request.content, QuestionsContent):
        pressable = _pressable(request, request.content)
        if pressable is not None and not pressable.allow_custom_answer:
            message.blocks[:] = [
                block for block in message.blocks if block["type"] != "context"
            ]
        elif pressable is not None:
            for block in message.blocks:
                if block["type"] == "context":
                    block["elements"][0]["text"] = (
                        "Choose a button, or reply in this thread with "
                        f'`{escape_mrkdwn(reference.handle)} "your answer"` '
                        "to give a different answer."
                    )
    if request.state == "resolved":
        content = request.content
        answer = (
            _answered_questions(request, content)
            if isinstance(content, QuestionsContent)
            else _answered(request, _approval(request))
        )
        if (
            responder_external_id
            and re.fullmatch(r"[UW][A-Z0-9]+", responder_external_id)
            and request.decided_by
        ):
            answer = answer.replace(
                _actor(request.decided_by), f"<@{responder_external_id}>"
            )
        answer = answer.replace(" — chosen by ", " · ").replace(
            " — answered by ", " · "
        )
        icon = "✅"
        if (
            isinstance(content, ApprovalContent)
            and request.result
            and isinstance(request.result.result, ApprovalResult)
        ):
            chosen = next(
                (
                    option
                    for option in content.options
                    if option.option_id == request.result.result.option_id
                ),
                None,
            )
            if chosen and chosen.decision == "decline":
                icon = "❌"
        summary = f"{icon} {_fit(reference.handle, 32)} · {answer}"

        title = summary
        if responder_external_id:
            title = title.replace(
                f"<@{responder_external_id}>", responder_name or responder_external_id
            )
        title = _truncate(plain_text(unescape(title)), _MAX_PLAN_TITLE)
        task_title = (
            plain_text(content.detail or "Permission details")
            if isinstance(content, ApprovalContent)
            else plain_text(content.title)
        )
        details = []
        if isinstance(content, ApprovalContent):
            if content.detail and len(task_title) > _MAX_PLAN_TASK_TITLE:
                details.append(
                    {
                        "type": "text",
                        "text": "\n" + _truncate(content.detail, _MAX_DETAIL),
                    }
                )
        else:
            description = (
                content.title + "\n" + "\n".join(q.prompt for q in content.questions)
            )
            details.append({"type": "text", "text": _truncate(description, _MAX_TITLE)})
        details.append(
            {
                "type": "text",
                "text": "\n" + plain_text(unescape(answer)).split(" · <@")[0],
            }
        )
        if responder_external_id and re.fullmatch(
            r"[UW][A-Z0-9]+", responder_external_id
        ):
            details.extend(
                [
                    {"type": "text", "text": " · "},
                    {"type": "user", "user_id": responder_external_id},
                ]
            )
        # Every rich-text leaf contributes to the same display budget. Allocate
        # the answer first so a long command/description cannot erase it.
        detail_blocks: list[dict[str, Any]] = []
        if isinstance(content, ApprovalContent):
            detail_blocks.append(
                {
                    "type": "rich_text_preformatted",
                    "elements": [
                        {"type": "text", "text": _truncate(content.title, _MAX_TITLE)}
                    ],
                }
            )
        command_size = sum(
            len(element.get("text", ""))
            for block in detail_blocks
            for element in block["elements"]
        )
        text_size = sum(len(element.get("text", "")) for element in details)
        overflow = max(0, command_size + text_size - _MAX_RESOLVED_DETAILS)
        if overflow and details:
            # The leading context is optional; keep the answer and actor at the end.
            context = details[0]
            context["text"] = _truncate(
                context.get("text", ""), max(0, len(context.get("text", "")) - overflow)
            )
        detail_blocks.append({"type": "rich_text_section", "elements": details})
        message = SlackMessage(
            text=summary,
            blocks=[
                {
                    "type": "plan",
                    "title": title,
                    "tasks": [
                        {
                            "task_id": _task_id(request.request_id),
                            "title": _truncate(task_title, _MAX_PLAN_TASK_TITLE),
                            "status": "complete",
                            "details": {
                                "type": "rich_text",
                                "elements": detail_blocks,
                            },
                        }
                    ],
                }
            ],
        )
    if unavailable_reason and request.state in {"open", "submitting"}:
        message.blocks[:] = [
            block
            for block in message.blocks
            if block["type"] not in {"actions", "input", "context"}
        ]
        notice = _fit(unavailable_reason, _MAX_SECTION)
        message.blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": notice}]}
        )
        message = SlackMessage(text=notice, blocks=message.blocks)
    message.blocks[0]["block_id"] = f"switch-request:{reference.token}"
    return message


def render_approval(
    request: SnapshotRequest, reference: RequestReference
) -> SlackMessage:
    """Render an approval as the card that stands for it right now.

    Open, it offers a button per option and is also answerable in words. Once
    an answer is in flight or the request has settled, the buttons go and the
    card says what became of it instead.
    """
    content = _approval(request)
    prompt = f"*{_HEADINGS[request.state]}*"
    if content.detail:
        prompt += f"\n> {_fit(content.detail, _MAX_DETAIL)}"
    command = content.title.replace("```", "``\u200b`")
    prompt += f"\n```\n{_fit(command, _MAX_TITLE)}\n```"

    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": prompt}}
    ]
    if request.state == "open" and content.options:
        # Only a card that is still offering buttons can exceed the limit, so a
        # settled one with too many options still redraws rather than sticking.
        if len(content.options) > _MAX_ELEMENTS:
            raise ValueError(
                f"Request {request.request_id} has {len(content.options)} options; "
                f"Slack renders at most {_MAX_ELEMENTS} buttons."
            )
        blocks.append(
            {
                "type": "actions",
                "block_id": f"{ANSWER_ACTION}:{request.request_id}",
                "elements": [_button(option, reference) for option in content.options],
            }
        )
    if request.state != "open" or not content.options:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": _footer(request, content, reference)}
                ],
            }
        )
    return SlackMessage(text=render_approval_text(request, reference), blocks=blocks)


def render_approval_text(request: SnapshotRequest, reference: RequestReference) -> str:
    """The same approval with no card at all.

    This is the notification fallback, and the form a person is answering when
    they type rather than press. Numbering matches the button order, so "1"
    means the same on both. It follows the request's state for the same reason
    the card does: a notification that still asks a settled question is a
    notification asking for an answer that cannot land.

    Slack reads a message's `text` as mrkdwn, so this is not a plain string it
    can be careless with: every value is escaped, and only the quote markers
    and the numbering are markup this wrote.
    """
    content = _approval(request)
    lines = [
        _quoted(
            f"Request {escape_mrkdwn(reference.handle)}: "
            f"{_fit_line(content.title, _MAX_TITLE)}"
        )
    ]
    if content.detail:
        lines.append(_quoted(_fit(content.detail, _MAX_DETAIL)))
    if request.state == "open":
        lines += [
            f"{index}. {_fit_line(option.label, _MAX_LABEL)}"
            for index, option in enumerate(content.options, start=1)
        ]
    lines.append(_footer(request, content, reference))
    return "\n".join(lines)


def _approval(request: SnapshotRequest) -> ApprovalContent:
    content = request.content
    if not isinstance(content, ApprovalContent):
        raise ValueError(
            f"Request {request.request_id} is not an approval: {content.kind}."
        )
    return content


def _footer(
    request: SnapshotRequest, content: ApprovalContent, reference: RequestReference
) -> str:
    """The one line under the card that says where the request has got to.

    Shared by the card and the text fallback so the two cannot disagree about
    whether something was answered. It returns text that is ready for mrkdwn:
    the framing is this file's own, and every value that came from anywhere
    else is escaped here, where it is also measured.
    """
    if request.state == "open":
        if not content.options:
            # Neither reader of the contract gives `options` a minimum
            # length, and the schema is still the wrong place to add one — see
            # `unanswerable`, which refuses the same defect a question apart.
            return NO_OPTIONS
        # Code spans, because the reader is meant to copy these and quote marks
        # around them are not part of the answer: `"R42 1"` parses as a handle
        # of `"R42`, which resolves to nothing and changes nothing on the card.
        # Slack draws a span from the backticks and the grammar strips them.
        #
        # The handle and the example are both shown because `R42 1` on its own
        # reads as one fixed string to type, and the number in it is the whole
        # decision.
        handle = escape_mrkdwn(reference.handle)
        return (
            f"Reply with `{handle}` and your choice, "
            f"e.g. `{handle} 1`, or press a button."
        )
    if request.state == "submitting":
        if request.decided_by is None:
            return "An answer is on its way."
        return f"Answering: {_actor(request.decided_by)}."
    if request.state == "resolved":
        return _answered(request, content)
    settled = request.result
    if settled is None:
        return "Closed without being answered."
    # A closed request reporting `answered` contradicts itself. Say both rather
    # than pick one, and never the word that would read as a decision.
    summary = CLOSED.get(
        settled.outcome,
        f"Closed, though the host called it {_fit(settled.outcome, _MAX_LABEL)}.",
    )
    if request.decided_by is not None:
        summary += f" Decided by {_actor(request.decided_by)}."
    return summary


def _answered(request: SnapshotRequest, content: ApprovalContent) -> str:
    settled = request.result
    result = settled.result if settled else None
    by = f" by {_actor(request.decided_by)}" if request.decided_by else ""
    if not isinstance(result, ApprovalResult):
        return f"Answered{by}, but the host did not say which option was chosen."
    chosen = next(
        (option for option in content.options if option.option_id == result.option_id),
        None,
    )
    # An option the content never offered still gets named rather than hidden:
    # the id is what the host said, and saying nothing would read as a plain
    # answer to a question that was not the one asked.
    label = _fit(chosen.label if chosen else result.option_id, _MAX_LABEL)
    scope = (
        " (applies for the rest of this session)"
        if chosen and chosen.decision == "acceptForSession"
        else ""
    )
    return f"{label}{scope} — chosen{by}." if by else f"{label}{scope}."


def _actor(decided_by: DecidedBy) -> str:
    return f"{_fit(decided_by.actor_id, _MAX_ACTOR)} from {surface_label(decided_by.surface)}"


def _button(option: ApprovalOption, reference: RequestReference) -> dict[str, Any]:
    action_id = f"{ANSWER_ACTION}:{option.option_id}"
    if len(action_id) > _MAX_ACTION_ID:
        raise ValueError(f"Option id is too long for Slack: {option.option_id!r}.")
    if len(reference.token) > _MAX_VALUE:
        raise ValueError("Request reference is too long for a Slack button value.")
    button: dict[str, Any] = {
        "type": "button",
        "action_id": action_id,
        "value": reference.token,
        "text": {
            "type": "plain_text",
            "text": _truncate(option.label, _MAX_BUTTON_TEXT),
            "emoji": True,
        },
    }
    if option.decision in _DANGEROUS:
        button["style"] = "danger"
    elif option.decision == "accept":
        button["style"] = "primary"
    return button


# ── Questions ────────────────────────────────────────────────────────────────


def render_questions(
    request: SnapshotRequest, reference: RequestReference
) -> SlackMessage:
    """Render a questions request as the card that stands for it right now.

    A question is not a permission, and the difference shows in what the card
    offers. Buttons appear only where a single press can finish the answer —
    one question, one choice — because a form that needs several answers cannot
    be assembled by pressing, and half-pressed controls with no draft behind
    them would submit whichever part was pressed last.

    Everything else is answered in words. The card numbers its questions and
    their options, and the footer says what to type against this particular
    form, so the instruction on the card is the grammar the parser accepts.
    """
    content = _questions(request)
    if len(content.questions) > _MAX_QUESTIONS:
        raise ValueError(
            f"Request {request.request_id} asks {len(content.questions)} questions; "
            f"Slack shows at most {_MAX_QUESTIONS} and every one has to be answered."
        )

    heading = _QUESTION_HEADINGS[request.state]
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{heading}*\n{_fit(content.title, _MAX_TITLE)}",
            },
        }
    ]
    open_now = request.state == "open"
    if open_now:
        blocks += [
            {"type": "section", "text": {"type": "mrkdwn", "text": section}}
            for section in (
                _question_section(position, question)
                for position, question in enumerate(content.questions, start=1)
            )
        ]
    pressable = _pressable(request, content)
    if pressable is not None:
        blocks.append(
            {
                "type": "actions",
                "block_id": f"{ANSWER_ACTION}:{request.request_id}",
                "elements": [
                    _option_button(option, reference) for option in pressable.options
                ],
            }
        )
    tickable = _tickable(request, content)
    if tickable is not None:
        blocks.append(
            {
                "type": "actions",
                "block_id": f"{ANSWER_ACTION}:{request.request_id}",
                "elements": [
                    _tick_boxes(tickable),
                    _send_ticks_button(reference),
                ],
            }
        )
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": _questions_footer(
                        request,
                        content,
                        reference,
                        buttons=pressable is not None,
                        ticks=tickable is not None,
                    ),
                }
            ],
        }
    )
    return SlackMessage(text=render_questions_text(request, reference), blocks=blocks)


def render_questions_text(request: SnapshotRequest, reference: RequestReference) -> str:
    """The same form with no card at all, and the whole of it.

    The notification and accessibility string, and what is left when blocks do
    not render. Numbering matches the card exactly, because the numbers are what
    an answer is made of, and unlike the card it never drops an option — it is
    not bound by a block limit.

    Whether a channel reader can see this at all when the message also carries
    blocks is not settled, so nothing here relies on it being visible: the card
    says out loud when it has cut a list rather than leaving the reader to find
    the rest in this.
    """
    content = _questions(request)
    lines = [
        _quoted(
            f"Request {escape_mrkdwn(reference.handle)}: "
            f"{_fit_line(content.title, _MAX_TITLE)}"
        )
    ]
    if request.state == "open":
        for position, question in enumerate(content.questions, start=1):
            lines.append(
                f"*{position}. {_fit_line(question.title, _MAX_QUESTION_TITLE)}*"
                if question.title
                else f"*{position}.*"
            )
            if question.prompt:
                lines.append(_quoted(_fit(question.prompt, _MAX_PROMPT)))
            lines += [
                _option_line(index, option)
                for index, option in enumerate(question.options, start=1)
            ]
    lines.append(
        _questions_footer(
            request,
            content,
            reference,
            buttons=_pressable(request, content) is not None,
            ticks=_tickable(request, content) is not None,
        )
    )
    return "\n".join(lines)


def _questions(request: SnapshotRequest) -> QuestionsContent:
    content = request.content
    if not isinstance(content, QuestionsContent):
        raise ValueError(
            f"Request {request.request_id} is not a set of questions: {content.kind}."
        )
    return content


def _pressable(request: SnapshotRequest, content: QuestionsContent) -> Question | None:
    """The one question a press could answer on its own, if there is one.

    Only while the request is open, and only when the whole form is a single
    choice out of a list Slack will draw. Anything else is answered in words.
    """
    if request.state != "open" or len(content.questions) != 1:
        return None
    question = content.questions[0]
    if question.multi_select or not question.options:
        return None
    if len(question.options) > _MAX_ELEMENTS:
        return None
    return question


def _tickable(request: SnapshotRequest, content: QuestionsContent) -> Question | None:
    """The one question a set of checkboxes could answer, if there is one.

    The counterpart of `_pressable` for a question that takes as many options
    as apply: only while the request is open, only when it is the whole form,
    and only when Slack will draw every option as a checkbox.
    """
    if request.state != "open" or len(content.questions) != 1:
        return None
    question = content.questions[0]
    if not question.multi_select or not question.options:
        return None
    if len(question.options) > _MAX_CHECKBOXES:
        return None
    return question


def _tick_boxes(question: Question) -> dict[str, Any]:
    """The question's options as checkboxes, each worth its number on the card.

    The value is the position rather than the option's id: Slack allows a
    checkbox value 75 characters and an option id is whatever the host chose.
    """
    return {
        "type": "checkboxes",
        "action_id": TICKS_ACTION,
        "options": [
            {
                "text": {
                    "type": "plain_text",
                    "text": _truncate(f"{position}. {option.label}", _MAX_BUTTON_TEXT),
                    "emoji": True,
                },
                "value": str(position),
            }
            for position, option in enumerate(question.options, start=1)
        ],
    }


def _send_ticks_button(reference: RequestReference) -> dict[str, Any]:
    if len(reference.token) > _MAX_VALUE:
        raise ValueError("Request reference is too long for a Slack button value.")
    return {
        "type": "button",
        "action_id": PICKS_ACTION,
        "value": reference.token,
        "style": "primary",
        "text": {"type": "plain_text", "text": SEND_TICKS_LABEL, "emoji": True},
    }


def ticked_positions(payload: dict[str, Any], block_id: str) -> list[str]:
    """What was ticked on the card when its send button was pressed.

    Slack reports a checkbox as it changes and again, whole, in the state of
    any later press on the same message. Only that state is read, so the
    answer is what the card showed at the moment it was sent.
    """
    values = ((payload.get("state") or {}).get("values") or {}).get(block_id) or {}
    selected = (values.get(TICKS_ACTION) or {}).get("selected_options") or []
    return [str(option.get("value") or "") for option in selected]


def _question_section(position: int, question: Question) -> str:
    """One question, numbered, with as many of its options as will fit.

    Slack rejects a section over 3000 characters and takes the whole post with
    it, so a long list is cut. The cut is said out loud, with the count and
    where the numbering resumes, and the numbering itself is untouched: an
    option that is not shown is still answerable by its number by anyone who
    knows it.

    That last part is the weak point, and it is open (CHOO-2621): the full list
    is in the message text, but whether a channel reader sees the text of a
    message that carries blocks is unverified. If they cannot, a cut option is
    one nobody can find, and this should refuse the way a form of more than
    `_MAX_QUESTIONS` does rather than cut.
    """
    heading = f"*{position}. {_fit(question.title, _MAX_QUESTION_TITLE)}*"
    if question.prompt:
        heading += f"\n{_fit(question.prompt, _MAX_PROMPT)}"

    lines: list[str] = []
    spent = len(heading)
    for index, option in enumerate(question.options, start=1):
        line = _option_line(index, option)
        if spent + len(line) + 1 > _MAX_SECTION:
            left = len(question.options) - index + 1
            lines.append(f"_…and {left} more, numbered {index} up. Answer by number._")
            break
        lines.append(line)
        spent += len(line) + 1
    return "\n".join([heading, *lines])


def _option_line(index: int, option: QuestionOption) -> str:
    line = f"{index}. {_fit_line(option.label, _MAX_LABEL)}"
    if option.description:
        line += f" — {_fit_line(option.description, _MAX_DESCRIPTION)}"
    return line


def _option_button(
    option: QuestionOption, reference: RequestReference
) -> dict[str, Any]:
    action_id = f"{ANSWER_ACTION}:{option.option_id}"
    if len(action_id) > _MAX_ACTION_ID:
        raise ValueError(f"Option id is too long for Slack: {option.option_id!r}.")
    if len(reference.token) > _MAX_VALUE:
        raise ValueError("Request reference is too long for a Slack button value.")
    return {
        "type": "button",
        "action_id": action_id,
        "value": reference.token,
        "text": {
            "type": "plain_text",
            "text": _truncate(option.label, _MAX_BUTTON_TEXT),
            "emoji": True,
        },
    }


def _questions_footer(
    request: SnapshotRequest,
    content: QuestionsContent,
    reference: RequestReference,
    *,
    buttons: bool,
    ticks: bool,
) -> str:
    """The one line under the form that says how to answer it, or how it went.

    Ready for mrkdwn, like the approval's: escaping happens here, beside the
    budget that measures it.
    """
    if request.state == "open":
        stuck = unanswerable(content.questions)
        if stuck is not None:
            return stuck
        example = f"`{_example(reference.handle, content.questions)}`"
        start = f"Reply with `{escape_mrkdwn(reference.handle)}`"
        if ticks:
            return (
                f"Tick all that apply and press {SEND_TICKS_LABEL}, or "
                f"{start[:1].lower()}{start[1:]} and their numbers, e.g. {example}."
            )
        if buttons:
            return f"{start} and your answer, e.g. {example}, or press a button."
        if len(content.questions) > 1:
            return (
                f"{start} and your answers, e.g. {example} "
                "— every question needs an answer."
            )
        return f"{start} and your answer, e.g. {example}."
    if request.state == "submitting":
        if request.decided_by is None:
            return "An answer is on its way."
        return f"Answering: {_actor(request.decided_by)}."
    if request.state == "resolved":
        return _answered_questions(request, content)
    settled = request.result
    if settled is None:
        return "Closed without being answered."
    summary = CLOSED.get(
        settled.outcome,
        f"Closed, though the host called it {_fit(settled.outcome, _MAX_LABEL)}.",
    )
    if request.decided_by is not None:
        summary += f" Decided by {_actor(request.decided_by)}."
    return summary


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
        return f"{escape_mrkdwn(handle)} {values[0]}"
    return f"{escape_mrkdwn(handle)} " + "; ".join(
        f"q{position}={value}" for position, value in enumerate(values, start=1)
    )


def _answered_questions(request: SnapshotRequest, content: QuestionsContent) -> str:
    settled = request.result
    result = settled.result if settled else None
    by = f" by {_actor(request.decided_by)}" if request.decided_by else ""
    # An empty `answers` is as legal as a missing result and says as little.
    # Neither reader gives the list a minimum length, and the settled event is
    # the host's rather than ours, so a card settled from the console or by a
    # host that answers nothing lands here. Without this the loop below produces
    # nothing and the whole footer comes out as " — answered by …." or, with no
    # actor, as a full stop: a card that looks answered and shows no answer.
    if not isinstance(result, QuestionsResult) or not result.answers:
        return f"Answered{by}, but the host did not say what was chosen."
    labels = {
        option.option_id: option.label
        for question in content.questions
        for option in question.options
    }
    titles = {question.question_id: question.title for question in content.questions}

    # Budgeted on the escaped text and one whole answer at a time. Measuring
    # before escaping would let a label full of `&` — a command line, a bit of
    # code — take a footer that looked well inside the limit past the 3000 a
    # context block accepts, and Slack rejects the whole update rather than the
    # block: the card would stop tracking the request it stands for. Cutting
    # the joined string afterwards is no good either, because the cut can land
    # inside an entity and show the reader a literal `&am`.
    said: list[str] = []
    spent = 0
    for position, answer in enumerate(result.answers, start=1):
        # An id the content never offered is still named rather than hidden,
        # for the same reason an approval names one: it is what the host said,
        # and dropping it would read as an answer to a question nobody asked.
        chosen = [
            _fit(labels.get(x, x), _MAX_LABEL) for x in answer.selected_option_ids
        ]
        if answer.custom_text:
            chosen.append(f"“{_fit(answer.custom_text, _MAX_LABEL)}”")
        title = _fit(titles.get(answer.question_id, answer.question_id), _MAX_LABEL)
        part = f"{title}: {', '.join(chosen) if chosen else 'nothing'}"
        if spent + len(part) + 2 > _MAX_ANSWERED:
            said.append(f"…and {len(result.answers) - position + 1} more")
            break
        said.append(part)
        spent += len(part) + 2
    answered = "; ".join(said)
    return f"{answered} — answered{by}." if by else f"{answered}."


# ── Activity ─────────────────────────────────────────────────────────────────


def with_mention(
    message: SlackMessage, *, notify_external_id: str | None
) -> SlackMessage:
    """Add the mention a post asking somebody to act carries.

    The note goes under the message rather than into it: what it sits under is
    a card — a warning, a request, or where the turn got to — and the card is
    what is being read.
    """
    if not notify_external_id or not re.fullmatch(r"[UW][A-Z0-9]+", notify_external_id):
        return message
    mention = f"<@{notify_external_id}>"
    message.blocks.append(
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"Needs attention: {mention}"}],
        }
    )
    return SlackMessage(text=f"{mention} {message.text}", blocks=message.blocks)


def render_attention(summary: str) -> SlackMessage:
    """One visible sentence for a turn or host error."""
    title = _truncate(plain_text(summary), _MAX_PLAN_TASK_TITLE)
    return SlackMessage(
        text=escape_mrkdwn(title),
        blocks=[
            {
                "type": "task_card",
                "task_id": "switch-attention",
                "title": title,
                "status": "error",
            }
        ],
    )


def render_activity(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None = None,
    status_only: bool = False,
) -> SlackMessage:
    """One turn, as the channel sees it: what was said, over what was done.

    The two are drawn differently because they are read differently. What the
    agent and the person said is the conversation, so it goes in the body at
    full size. What the agent *did* is a hundred lines of tool calls nobody
    reads unless something looks wrong, so it goes in a `plan` block under
    them: one header carrying where the turn got to, collapsed, with a card per
    step inside for whoever opens it. That is a placement decision, not an
    access one: both are visible to everyone in the channel, and nothing here
    decides who those people are.

    A turn with nothing done has no plan to draw, so its state goes in a
    context line instead — the header is part of the plan, and a plan with no
    tasks is a disclosure with nothing behind it.

    Tool activity is gathered into that one block rather than interleaved. A
    turn alternates between saying and doing, so keeping the order would put a
    paragraph, six tool lines, another paragraph — and the thing a reader came
    for is the paragraphs.

    Long turns are cut from the front, keeping what happened most recently,
    because that is the end a reader is looking at. Both cuts say how much they
    took: a turn that quietly showed half of itself would read as a turn that
    only did half.

    Somewhere in it is the turn's own state, because this message is edited in
    place as the turn runs and a reader has to be able to tell a turn that
    finished from one that stopped.

    Only the agent's own words are the conversation here. A person's message
    is skipped rather than shown quoted back: the turn always opens with one
    — the command that started it, echoed as its first item — and showing it
    back to the room it was typed in is only ever telling someone what they
    just said.
    """
    if status_only:
        state = status_line(
            items, turn, elapsed_seconds=elapsed_seconds, awaiting=None
        ) or turn_state(items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds)
        if turn.status not in TURN_ENDED:
            return SlackMessage(
                text=state,
                blocks=[
                    {
                        "type": "task_card",
                        "task_id": _task_id(turn.turn_id),
                        "title": _truncate(state, _MAX_PLAN_TASK_TITLE),
                        "status": "in_progress",
                    },
                ],
            )
        return SlackMessage(text=state, blocks=[_context(state)])
    said = [item for item in items if item.kind == "assistant-message"]
    did = [
        item
        for item in items
        if item.kind == "tool-activity"
        or (item.kind == "user-message" and in_activity_log(item))
    ]

    blocks: list[dict[str, Any]] = []
    hidden = max(len(said) - _MAX_MESSAGES, 0)
    if hidden:
        blocks.append(_context(f"_…{hidden} earlier in this turn, not shown._"))
    blocks += [
        {"type": "section", "text": {"type": "mrkdwn", "text": _message_text(item)}}
        for item in said[len(said) - _MAX_MESSAGES :]
    ]
    if did:
        blocks.append(_plan(items, did, turn, elapsed_seconds=elapsed_seconds))
    else:
        state = turn_state(
            items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds
        )
        blocks.append(_context(f"_{state}_"))
    return SlackMessage(
        text=render_activity_text(items, turn, elapsed_seconds=elapsed_seconds),
        blocks=blocks,
    )


def render_turn_with_request(
    items: list[Item],
    turn: TurnUpsert,
    request: SnapshotRequest,
    reference: RequestReference,
    *,
    elapsed_seconds: float | None = None,
) -> SlackMessage:
    """One message for a turn whose request is drawn with it, not apart from it.

    Everything `render_activity` already draws, with the request's own card
    content appended after it — same buttons, same footer, same settled
    wording, because a request drawn here is not a different card, only a
    different place to put the one `render_request` already knows how to
    draw. `render_request` already marks its own first block for
    `find_request_card`, which scans every block of a message rather than
    only the first, so that marker needs no help finding it from here.

    The combined `text` is bounded the same way `render_activity_text` bounds
    itself, and for the same reason: each half is already under Slack's
    40,000-character cap on its own, but nothing stopped the *sum* clearing
    it, and the request is the half someone has to press to unstick the
    session — dropping it to make room would be the one drop this cannot
    make silently.
    """
    activity = render_activity(items, turn, elapsed_seconds=elapsed_seconds)
    card = render_request(request, reference)
    blocks = activity.blocks + card.blocks
    text = "\n\n".join(_within([activity.text, card.text], _MAX_TEXT))
    return SlackMessage(text=text, blocks=blocks)


def render_activity_text(
    items: list[Item], turn: TurnUpsert, *, elapsed_seconds: float | None = None
) -> str:
    """The same turn with no card at all.

    The notification string, and what a reader is left with if blocks do not
    render, so it carries the doing as well as the saying rather than assuming
    the context block arrived.

    Each block has its own budget, but `text` is one string with a cap of its
    own and twenty of them clear it, so the whole is bounded too — the same end
    kept, and again saying what it dropped.

    Only the agent's own words, same as `render_activity`: a person's message
    is skipped rather than shown quoted back.
    """
    said = [item for item in items if item.kind == "assistant-message"]
    did = [
        item
        for item in items
        if is_tool_call(item) or (item.kind == "user-message" and in_activity_log(item))
    ]

    lines: list[str] = []
    hidden = max(len(said) - _MAX_MESSAGES, 0)
    if hidden:
        lines.append(f"…{hidden} earlier in this turn, not shown.")
    lines += [_message_text(item) for item in said[len(said) - _MAX_MESSAGES :]]
    lines += _activity_lines(did)
    lines += subagent_lines(items, fit=lambda text, size: _fit(text, size))
    lines.append(
        turn_state(items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds)
    )
    return "\n".join(_within(lines, _MAX_TEXT))


def _within(entries: list[str], limit: int) -> list[str]:
    """The last of these entries that fit, whole, with a note for the rest.

    Entries, not lines: one of them is a whole message and may be hundreds of
    lines, the next is a single tool call. Dropping eight messages and calling
    it eight lines would undercount what was taken by two orders of magnitude,
    which is the one thing this cut exists to avoid.
    """
    kept: list[str] = []
    spent = 0
    for entry in reversed(entries):
        if spent + len(entry) + 1 > limit:
            kept.append(f"…{len(entries) - len(kept)} earlier entries, not shown.")
            break
        kept.append(entry)
        spent += len(entry) + 1
    kept.reverse()
    return kept


def _message_text(item: Item) -> str:
    """One thing the agent said, fit to a section's budget."""
    return _fit(item.text, _MAX_MESSAGE) if item.text else "_(nothing said)_"


def _activity_lines(items: list[Item]) -> list[str]:
    """The tool log, newest end kept, each line marked with how it went."""
    lines: list[str] = []
    spent = 0
    for position, item in enumerate(reversed(items), start=1):
        title = _fit(item.title, _MAX_ACTIVITY_TITLE) if item.title else "_(untitled)_"
        if item.kind == "user-message":
            excerpt = (
                _fit(" ".join(item.text.split()), _MAX_ACTIVITY_DETAIL)
                if item.text
                else "(attachment)"
            )
            line = f"{STEERED_MARKER}: {excerpt}"
        else:
            line = f"{_ACTIVITY[item.status]} {title}"
            if item.text:
                line += f" — {_fit(item.text, _MAX_ACTIVITY_DETAIL)}"
        if position > _MAX_ACTIVITY_LINES or spent + len(line) + 1 > _MAX_ACTIVITY:
            lines.append(f"_…and {len(items) - position + 1} more before these._")
            break
        lines.append(line)
        spent += len(line) + 1
    lines.reverse()
    return lines


def render_activity_plan(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None = None,
    interrupt_turn_id: str | None = None,
    finished_order: tuple[str, ...] = (),
    awaiting: str | None = None,
    step_seconds: dict[str, float] | None = None,
) -> SlackMessage:
    """A turn's activity as one plan block: the header, and the steps behind it.

    What a stream draws, drawn as an ordinary message instead, for a thread a
    stream could not be opened in. The two have to agree — a reader should not
    be able to tell which transport carried their turn — so both take their
    header from `_activity_title` and settle their cards the same way.

    What the agent said goes in here too, interleaved with the calls in the
    order the session produced it. The plan is the only part of this message a
    reader opens rather than is shown, so it is the only place prose can go
    without putting it in the channel: nothing else here is collapsed. Prose
    reaches a Slack channel no other way — an agent's console narration is not
    posted to the room unless the agent posts it — so without this the turn's
    reasoning is simply not available to a reader who wants it.

    One section and no more, which is the one place this path cannot follow the
    streamed one: `chat.postMessage` refuses a message holding two plan blocks
    outright, where a stream accepts any number of them. So a long turn shows
    its newest section and says in the header what it dropped, rather than the
    previous section a streamed turn keeps.

    A turn that has neither called nor said anything still draws the section,
    because the session card in it is a card — this one message stands in for
    both of the two it replaced, and the second of those was a status line that
    appeared before the turn had done anything.
    """
    title = _truncate(
        _activity_title(
            items, turn, elapsed_seconds=elapsed_seconds, awaiting=awaiting
        ),
        _MAX_PLAN_TITLE,
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "plan",
            "title": title,
            "tasks": _now_cards(
                items, turn, finished_order, awaiting, step_seconds or {}
            ),
        }
    ]
    _fit_details(blocks, _MAX_POST_BYTES)
    # After the fit, and never part of it: the control is a fixed few hundred
    # bytes that must survive whatever trimming the steps need, and a message
    # that dropped its stop button to make room for one more step line would
    # have traded the only thing on it a reader can act on.
    control = _interrupt_block(interrupt_turn_id, turn, STREAM_SLOTS[len(blocks)])
    if control is not None:
        blocks.append(control)
    return SlackMessage(text=escape_mrkdwn(title), blocks=blocks)


@dataclass
class StreamedActivity:
    """A turn's activity as the blocks a stream is built from.

    The whole turn every time, not a delta: which of these Slack has already
    been told is the streaming adapter's bookkeeping, because only it knows
    what its own appends landed. Keeping that out of here leaves this a pure
    function of the turn, testable without a stream.

    `title` is not one of the blocks and is never sent. It is the one line the
    message amounts to, which is what a failed publication has to report to a
    caller that cannot know how Slack was going to draw it.

    `spent_control` is what to write over a stop control this draw does not
    replace, and is set whenever the draw carries no control of its own. Only
    the adapter can say whether to send it, because only the adapter knows
    whether the message ever had a control to be rid of; what it cannot work
    out for itself is which block that control is in, and this says.
    """

    title: str
    blocks: list[dict[str, Any]]
    spent_control: dict[str, Any] | None


def render_activity_stream(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None = None,
    interrupt_turn_id: str | None = None,
    finished_order: tuple[str, ...] = (),
    awaiting: str | None = None,
    step_seconds: dict[str, float] | None = None,
) -> StreamedActivity:
    """The same turn as `render_activity_plan`, shaped for `chat.appendStream`.

    Sections and nothing else. A stream can carry its own plan, addressed with
    chunks, and that is what used to hold the status line — but a plan that
    grows cannot take a card back, so it could never hold the steps, and it
    cost the message a line of its own above them. The whole turn is drawn
    instead in ordinary `plan` blocks carried inside the stream, addressed by
    `block_id` and replaced whole, which can hold a different fifty than they
    held a minute ago.

    So the message collapses to the heading of its newest section: where the
    turn got to and how long it has been there, on the section a reader would
    open to watch it carry on. A settled section above it is headed by the range
    it holds, which is what makes it legible as history rather than as a second
    thing to read.

    Measured before it was built: a stream with no plan chunks at all still
    draws its blocks, and the title of a plan with no cards in it draws nothing
    — so there is no invisible header left behind by dropping it.
    """
    title = _truncate(
        _activity_title(
            items, turn, elapsed_seconds=elapsed_seconds, awaiting=awaiting
        ),
        _MAX_PLAN_TITLE,
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "plan",
            "block_id": STREAM_SLOTS[0],
            "title": title,
            "tasks": _now_cards(
                items, turn, finished_order, awaiting, step_seconds or {}
            ),
        }
    ]
    _fit_details(blocks, _MAX_STREAM_BYTES)
    # Read off the last section before the control is appended: the title is the
    # heading of the newest plan block, and the control has no title at all.
    title = blocks[-1]["title"]
    slot = STREAM_SLOTS[len(blocks)]
    control = _interrupt_block(interrupt_turn_id, turn, slot)
    if control is None:
        return StreamedActivity(
            title=title, blocks=blocks, spent_control=_spent_control(slot)
        )
    blocks.append(control)
    return StreamedActivity(title=title, blocks=blocks, spent_control=None)


def _spent_control(block_id: str) -> dict[str, Any]:
    """What a stream puts where its stop control was, once there is none.

    A stream cannot take a block back. Measured: a block left out of an append
    stays exactly as it was drawn — the reader keeps a live-looking button over
    a turn that has ended — and the only way to be rid of one is to send
    something else under the same `block_id`. So the control is not omitted at
    the end of a turn, it is overwritten, and this is what with.

    A divider because it is the emptiest block Slack has: it carries no text to
    read and nothing to press, and a thin rule under a finished turn reads as
    the end of it rather than as a leftover. An ordinary post has no such
    problem and simply stops drawing the control, so this is the streamed path's
    alone.

    Only ever the slot the sections stop at. A control the turn has since grown
    past is already gone: the section that took its place wrote over it, which
    is how the control moves down at all.
    """
    return {"type": "divider", "block_id": block_id}


def _live(items: list[Item], turn: TurnUpsert) -> bool:
    """Whether the turn's status is still moving: it runs, or work it started
    carries on in the background."""
    return turn.status not in TURN_ENDED or bool(background_work(items, turn))


def _session_card(*, live: bool, details: str | None) -> dict[str, Any]:
    """The first card of a section, which holds the section's glyph.

    `live` rather than the turn's status, because only the section holding the
    live end of the turn should spin: Slack draws a block's glyph from the cards
    in it, and a settled section showing a spinner would point at a place where
    nothing is happening. On the live section it is this card that guarantees
    the spinner, which the steps cannot — between two calls every step card is
    settled, and the heading would show a check beside "Working…". A section is
    still drawn for a turn that has not done anything yet, and this card is what
    it holds.

    Its title carries the live counts (`status_details`), which are for whoever
    opens the section rather than for the line everyone reads.
    """
    return {
        "task_id": _SESSION_CARD,
        "title": _truncate(details, _MAX_PLAN_TASK_TITLE)
        if details
        else "Switch session",
        "status": "in_progress" if live else "complete",
    }


def _interrupt_block(
    interrupt_turn_id: str | None, turn: TurnUpsert, block_id: str
) -> dict[str, Any] | None:
    """The stop control, or None where there is nothing for it to stop.

    Three things have to hold before it is drawn, and each removes it on its
    own. There has to be a running turn to name — a session between turns has
    nothing to interrupt, and a button that can only be refused is worse than no
    button. The message's own turn has to be unfinished — a reader scrolling
    past yesterday's turn is not offered a control over today's work, whatever
    is running now. And the caller has to have found the session interruptible
    at all; a session whose provider cannot be interrupted never gets one.

    `block_id` is the slot the control occupies, which its caller works out
    from how much of the turn is above it. It is passed in rather than fixed
    because on a stream that slot moves down as the turn grows, and it is the
    caller that knows what a redraw is going to leave the control sitting
    under. A press is routed on the `action_id`, so nothing downstream reads
    it.

    `value` carries the turn rather than the `action_id` because Slack hands
    both back unchanged and only one of them is bounded generously enough to
    stop mattering: 2000 characters against 255. The id stays constant so the
    press can be routed on it without parsing.

    A queued turn's control has to say what it does, because there the button is
    not about the message it sits on, and a bare "Stop current work" under a
    message reading "Queued" invites a reader to take it as a cancel. An
    `actions` block holds interactive elements and nothing else, so the sentence
    needs a block that can carry text: the button becomes the accessory of a
    section instead. A running turn needs no such sentence and keeps the plain
    `actions` block, so the control is a button and not a paragraph.

    Measured against Slack before it was written: both shapes are accepted in a
    stream and in an ordinary post, and a stream accepts one replacing the other
    under the same `block_id`, which is what a turn leaving the queue does.
    """
    if interrupt_turn_id is None or turn.status in TURN_ENDED:
        return None
    button = {
        "type": "button",
        "action_id": INTERRUPT_ACTION,
        "text": {"type": "plain_text", "text": INTERRUPT_LABEL},
        "style": "danger",
        "value": _truncate(interrupt_turn_id, _MAX_VALUE),
    }
    if turn.status == "queued":
        return {
            "type": "section",
            "block_id": block_id,
            "text": {"type": "plain_text", "text": INTERRUPT_QUEUED_NOTE},
            "accessory": button,
        }
    return {
        "type": "actions",
        "block_id": block_id,
        "elements": [button],
    }


def _activity_title(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None,
    awaiting: str | None,
) -> str:
    """The one line a reader gets with the plan collapsed.

    While the agent works it is the `status_line`. Otherwise it is where the
    turn got to, which `turn_state` words for every platform.
    """
    live = status_line(items, turn, elapsed_seconds=elapsed_seconds, awaiting=awaiting)
    if live is not None:
        return live
    return turn_state(items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds)


def _now_cards(
    items: list[Item],
    turn: TurnUpsert,
    finished_order: tuple[str, ...],
    awaiting: str | None,
    step_seconds: dict[str, float],
) -> list[dict[str, Any]]:
    """What the expanded status shows: where the turn stands now.

    What the agent is doing this moment first (`_now_card`), then the work
    left in the background, then one card holding what is done, then the
    turn's totals (`_session_card`). A card opens only where it has something
    to add. No command is shown, and none of the agent's narration, which is
    in its own posts.
    """
    cards: list[dict[str, Any]] = []
    now = _now_card(items, turn, awaiting, step_seconds)
    if now is not None:
        cards.append(now)
    background = _background_card(items, turn, step_seconds)
    if background is not None:
        cards.append(background)
    done = _done_card(items, turn, finished_order, step_seconds)
    if done is not None:
        cards.append(done)
    cards.append(
        _session_card(live=_live(items, turn), details=status_details(items, turn))
    )
    return cards[:_MAX_PLAN_TASKS]


_NOW_CARD = "switch-now"
# What each kind of tool call is doing, then what it did, by the tool's name.
_TOOL_KINDS: dict[str, tuple[str, str]] = {
    "Bash": ("Running a command", "Ran a command"),
    "BashOutput": ("Reading a command's output", "Read a command's output"),
    "KillShell": ("Stopping a command", "Stopped a command"),
    "KillBash": ("Stopping a command", "Stopped a command"),
    "Monitor": ("Watching for events", "Watched for events"),
    "Task": ("Running a sub-agent", "Ran a sub-agent"),
    "Agent": ("Running a sub-agent", "Ran a sub-agent"),
    "Read": ("Reading a file", "Read a file"),
    "Write": ("Writing a file", "Wrote a file"),
    "Edit": ("Editing a file", "Edited a file"),
    "MultiEdit": ("Editing a file", "Edited a file"),
    "NotebookEdit": ("Editing a notebook", "Edited a notebook"),
    "Glob": ("Finding files", "Found files"),
    "Grep": ("Searching files", "Searched files"),
    "LS": ("Listing files", "Listed files"),
    "WebFetch": ("Fetching a web page", "Fetched a web page"),
    "WebSearch": ("Searching the web", "Searched the web"),
    "TodoWrite": ("Updating the to-do list", "Updated the to-do list"),
    "Skill": ("Using a skill", "Used a skill"),
    "ToolSearch": ("Looking up tools", "Looked up tools"),
    "ExitPlanMode": ("Presenting a plan", "Presented a plan"),
    "AskUserQuestion": ("Asking a question", "Asked a question"),
}
# Switch's own tools, in the words of what each does in the room.
_SWITCH_TOOLS: dict[str, tuple[str, str]] = {
    "post_message": ("Posting to the room", "Posted to the room"),
    "send_targeted_message": (
        "Messaging someone in the room",
        "Messaged someone in the room",
    ),
    "send_attachment": ("Sending a file to the room", "Sent a file to the room"),
    "download_attachment": ("Downloading a file", "Downloaded a file"),
    "read_context": ("Reading the room", "Read the room"),
    "connect_to_room": ("Joining a room", "Joined a room"),
    "list_participants": ("Checking who is in the room", "Checked who is in the room"),
    "list_rooms": ("Listing its rooms", "Listed its rooms"),
    "list_all_rooms": ("Listing rooms", "Listed rooms"),
    "get_room_detail": ("Looking up a room", "Looked up a room"),
    "create_room": ("Creating a room", "Created a room"),
    "list_agents": ("Listing agents", "Listed agents"),
    "get_agent_detail": ("Looking up an agent", "Looked up an agent"),
    "get_my_context": ("Looking up its owner's setup", "Looked up its owner's setup"),
    "load_internal_documents": ("Reading room documents", "Read room documents"),
    "list_references": (
        "Listing the room's references",
        "Listed the room's references",
    ),
    "assume_role": ("Taking on a role", "Took on a role"),
    "release_role": ("Releasing a role", "Released a role"),
    "read_skill": ("Reading a skill", "Read a skill"),
}
_BACKGROUND_KIND_SENTENCES = {
    "subagent": "Running a sub-agent",
    "shell": "Running a command",
    "other": "Running a task",
}


def _demangled(name: str) -> str:
    """A tool's name as words: `getJiraIssue` and `get_jira_issue` as
    "get jira issue". A word in capitals stays as it is."""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)
    said = [
        word if word.isupper() and len(word) > 1 else word.lower() for word in words
    ]
    return " ".join(said) or name


def _tool_kind(item: Item, *, done: bool) -> str:
    """What kind of work a call is, in a few words, never its command: from the
    name of the tool it called. Switch's own tools say what they do in the
    room, another server's tools are named with their server, and a call whose
    host did not name its tool is "a tool call"."""
    if is_subagent(item):
        return "Ran a sub-agent" if done else "Running a sub-agent"
    tool = item.tool or ""
    if tool in _TOOL_KINDS:
        return _TOOL_KINDS[tool][done]
    if tool.startswith("mcp__"):
        _, _, rest = tool.partition("mcp__")
        server, _, name = rest.partition("__")
        if server == "switch" and name in _SWITCH_TOOLS:
            return _SWITCH_TOOLS[name][done]
        label = _demangled(name or server)
        owner = " ".join(word.capitalize() for word in re.split(r"[-_]+", server))
        return f"{owner}: {label}" if name else label
    if tool:
        sentence = _demangled(tool)
        return sentence[:1].upper() + sentence[1:]
    return "Ran a tool call" if done else "Running a tool call"


def _step_label(item: Item, *, done: bool) -> str:
    """A call named in the agent's words where it gave them, else by its kind."""
    described = " ".join((item.description or "").split())
    if is_subagent(item):
        named = described or " ".join(item.title.split())
        kind = _tool_kind(item, done=done)
        return f"{kind}: {named}" if named else kind
    return described or _tool_kind(item, done=done)


def _duration(seconds: float | None, *, running: bool) -> str | None:
    """How long a call has run, on the status clock's steps while it runs so
    that it moves with the clock, or to the second once it has finished."""
    if seconds is None:
        return None
    if running:
        return format_clock(clock_reading(seconds, WATCHED_CLOCK))
    return format_clock(seconds)


def _outcome(item: Item, *, ended: bool) -> str | None:
    """How a call ended where that was not simply done, as its host said."""
    if is_subagent(item):
        state = subagent_state(item)
        return None if state in ("done", "running") else state
    if item.status == "in-progress":
        return "unfinished" if ended else None
    if item.status in ("failed", "declined"):
        return item.status
    return None


def _step_line(
    item: Item, step_seconds: dict[str, float], *, done: bool, ended: bool
) -> str:
    running = item.status == "in-progress" and not ended
    parts = [
        _step_label(item, done=done),
        _duration(step_seconds.get(item.item_id), running=running),
        _outcome(item, ended=ended),
    ]
    return " · ".join(part for part in parts if part)


def _open_items(items: list[Item], turn: TurnUpsert) -> list[Item]:
    """The calls still open while the turn runs, less a subagent that is the
    background card's."""
    if turn.status != "running":
        return []
    in_background = {
        " ".join(task.description.split()) for task in turn.background or []
    }
    return [
        item
        for item in items
        if item.kind == "tool-activity"
        and item.status == "in-progress"
        and not (
            is_subagent(item)
            and " ".join((item.description or item.title).split()) in in_background
        )
    ]


def _now_title(items: list[Item], turn: TurnUpsert, awaiting: str | None) -> str:
    """What the agent is doing this moment, in a few words: waiting on a person;
    the one call it has open, by its kind; how many it has open; or else
    writing its reply, or thinking."""
    if awaiting is not None:
        return (
            "Waiting for approval"
            if awaiting == "approval"
            else "Waiting for an answer"
        )
    open_items = _open_items(items, turn)
    if len(open_items) == 1:
        [item] = open_items
        if is_subagent(item):
            return _step_label(item, done=False)
        return _tool_kind(item, done=False)
    if open_items:
        calls = sum(1 for item in open_items if not is_subagent(item))
        subagents = len(open_items) - calls
        parts = [
            f"{calls} tool call" + ("" if calls == 1 else "s") if calls else None,
            (
                f"{subagents} sub-agent" + ("" if subagents == 1 else "s")
                if subagents
                else None
            ),
        ]
        return "Running " + " · ".join(part for part in parts if part)
    if any(
        item.kind == "assistant-message" and item.status == "in-progress"
        for item in items
    ):
        return "Writing the reply"
    return "Thinking"


def _now_card(
    items: list[Item],
    turn: TurnUpsert,
    awaiting: str | None,
    step_seconds: dict[str, float],
) -> dict[str, Any] | None:
    """What the agent is doing this moment, while the turn runs (`_now_title`).
    One open call carries its time on the card; several open to each one, by
    the agent's words or its kind, with its time."""
    if turn.status != "running":
        return None
    title = _now_title(items, turn, awaiting)
    open_items = [] if awaiting is not None else _open_items(items, turn)
    card: dict[str, Any] = {"task_id": _NOW_CARD, "status": "in_progress"}
    if len(open_items) == 1:
        took = _duration(step_seconds.get(open_items[0].item_id), running=True)
        title = " · ".join(part for part in (title, took) if part)
    elif open_items:
        card["details"] = _listed(
            [
                _step_line(item, step_seconds, done=False, ended=False)
                for item in open_items
            ],
            notes=[],
        )
    card["title"] = _truncate(title, _MAX_PLAN_TASK_TITLE)
    return card


def _background_card(
    items: list[Item], turn: TurnUpsert, step_seconds: dict[str, float]
) -> dict[str, Any] | None:
    """The work left running in the background, as one card, each job with how
    long it has run: named on the card when there is one job, opening to its
    kind and time; listed inside it when there are more."""
    if turn.background is not None:
        jobs = [
            (task.kind, " ".join(task.description.split())) for task in turn.background
        ]
    elif turn.status in TURN_ENDED:
        jobs = [
            ("subagent", " ".join((item.description or item.title).split()))
            for item in background_subagents(items, turn)
        ]
    else:
        jobs = []
    if not jobs:
        return None
    started_by = {
        " ".join((item.description or item.title).split()): item.item_id
        for item in items
        if item.kind == "tool-activity" and item.status != "failed"
    }

    def took(what: str) -> str | None:
        item_id = started_by.get(what)
        return _duration(step_seconds.get(item_id) if item_id else None, running=True)

    named = [
        (
            f"Sub-agent: {what or 'untitled'}"
            if kind == "subagent"
            else what or "Untitled task"
        )
        for kind, what in jobs
    ]
    card: dict[str, Any] = {"task_id": _BACKGROUND_CARD, "status": "in_progress"}
    if len(named) == 1:
        kind, what = jobs[0]
        card["title"] = _truncate(f"In background: {named[0]}", _MAX_PLAN_TASK_TITLE)
        line = " · ".join(
            part for part in (_BACKGROUND_KIND_SENTENCES[kind], took(what)) if part
        )
        card["details"] = _listed([line], notes=[])
    else:
        card["title"] = f"In background: {len(named)} tasks"
        card["details"] = _listed(
            [
                " · ".join(part for part in (name, took(what)) if part)
                for name, (_, what) in zip(named, jobs, strict=True)
            ],
            notes=[],
        )
    return card


def _done_card(
    items: list[Item],
    turn: TurnUpsert,
    finished_order: tuple[str, ...],
    step_seconds: dict[str, float],
) -> dict[str, Any] | None:
    """What the turn has finished, as one card: the count, opening to every
    finished call, in the agent's words where it gave them and by its kind
    where it did not, with how long it took and how it ended where that was
    not simply done. A call still open on a turn that has stopped is listed as
    unfinished, since it never will be. A call that left work running in the
    background is the background card's until that work ends, and is listed
    here from then on. Listed in the order the calls finished
    (`finished_order`); a call that order does not know keeps its place behind
    those it does."""
    rank = {item_id: index for index, item_id in enumerate(finished_order)}
    items = sorted(items, key=lambda item: rank.get(item.item_id, len(rank)))
    ended = turn.status in TURN_ENDED
    in_background = {
        " ".join(task.description.split())
        for task in turn.background or []
        if task.kind != "subagent"
    }
    lines: list[str] = []
    calls = subagents = 0
    for item in items:
        if item.kind != "tool-activity":
            continue
        if item.status == "in-progress" and (is_subagent(item) or not ended):
            continue
        described = " ".join((item.description or "").split())
        if (
            not is_subagent(item)
            and item.status == "completed"
            and described
            and described in in_background
        ):
            continue
        if is_subagent(item):
            subagents += 1
        else:
            calls += 1
        lines.append(_step_line(item, step_seconds, done=True, ended=ended))
    if not calls and not subagents:
        return None
    counted = [
        f"{calls} tool call" + ("" if calls == 1 else "s") if calls else None,
        f"{subagents} sub-agent" + ("" if subagents == 1 else "s")
        if subagents
        else None,
    ]
    return {
        "task_id": _DONE_CARD,
        "title": "Done: " + " · ".join(part for part in counted if part),
        "status": "complete",
        "details": _listed(lines, notes=[]),
    }


def _listed(lines: list[str], *, notes: list[str]) -> dict[str, Any]:
    """A card's detail: the lines as a bulleted list, newest first, then in
    italics, outside the list, how many older ones it left out and any `notes`.

    Slack folds a card's list to its first three entries behind "Show more", so
    newest first is what puts the latest in view. `_MAX_LISTED` only keeps a
    long turn's card inside what Slack accepts."""
    shown = lines[-_MAX_LISTED:][::-1]
    hidden = len(lines) - len(shown)
    remarks = ([f"{hidden} more not shown"] if hidden else []) + notes
    elements: list[dict[str, Any]] = []
    if shown:
        elements.append(
            {
                "type": "rich_text_list",
                "style": "bullet",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "text", "text": _truncate(line, _MAX_LIST_LINE)}
                        ],
                    }
                    for line in shown
                ],
            }
        )
    elements += [
        {
            "type": "rich_text_section",
            "elements": [{"type": "text", "text": remark, "style": {"italic": True}}],
        }
        for remark in remarks
    ]
    return {"type": "rich_text", "elements": elements}


def status_line(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None,
    awaiting: str | None,
) -> str | None:
    """The one line a reader watches while the agent works, or None where the
    turn's own state says more (queued, stopped, failed, or simply done).

    What the agent is doing, then how long the turn has run: the step it has
    open in its own words where it gave them, and otherwise what the first
    card inside says (`_now_title`): waiting on a person, the kind of call it
    has open, or thinking. Nothing technical: no command, and none of the
    counts, which are on the last card inside.

    A turn that finished well while subagents it started carry on in the
    background stays up, saying so, until the last of them ends. Its clock keeps
    counting from the start of the turn.
    """
    clock = (
        format_clock(clock_reading(elapsed_seconds, WATCHED_CLOCK))
        if elapsed_seconds is not None
        else None
    )
    jobs = background_jobs(items, turn)
    if jobs:
        named = [what for _, what in jobs if what]
        if named:
            doing = named[-1]
            if len(jobs) > 1:
                doing += f" and {len(jobs) - 1} more"
        elif len(jobs) == 1:
            doing = "Background task"
        else:
            doing = f"{len(jobs)} background tasks"
        if not background_is_working(items, turn):
            clock = None
    elif turn.status == "running":
        doing = _described(items, turn) or _now_title(items, turn, awaiting)
    else:
        return None
    return " · ".join(part for part in (doing, clock) if part)


def status_details(items: list[Item], turn: TurnUpsert) -> str | None:
    """The counts behind the status line, for the first card inside it: how
    many messages the turn is answering (once more than the one that started
    it), the tokens written, and the tool calls made (subagents are their own
    thing and not counted). None while there is nothing to count, or once the
    turn has nothing live to report."""
    if turn.status != "running" and not background_work(items, turn):
        return None
    calls = sum(1 for item in items if is_tool_call(item))
    received = 1 + sum(1 for item in items if is_steered(item))
    parts = [
        f"Got {received} messages" if received > 1 else None,
        _tokens(turn.output_tokens) if turn.output_tokens else None,
        (f"{calls} tool call" if calls == 1 else f"{calls} tool calls")
        if calls
        else None,
    ]
    return " · ".join(part for part in parts if part) or None


def _described(items: list[Item], turn: TurnUpsert) -> str | None:
    """The newest open call the agent described in its own words, while it is
    open. A call that has finished names nothing: what follows it is the
    agent's next move, not that call."""
    for item in reversed(_open_items(items, turn)):
        if is_subagent(item):
            continue
        described = " ".join((item.description or "").split())
        if described:
            return described
    return None


def _tokens(count: int) -> str:
    """A token count as Claude Code words it: `356 tokens`, `12.3k tokens`."""
    if count < 1000:
        return f"{count} tokens"
    if count < 999_950:
        return f"{count / 1000:.1f}k tokens".replace(".0k", "k")
    return f"{count / 1_000_000:.1f}M tokens".replace(".0M", "M")


def _plan(
    items: list[Item],
    did: list[Item],
    turn: TurnUpsert,
    *,
    elapsed_seconds: float | None = None,
) -> dict[str, Any]:
    """The tool log as a plan: a header to read, and the steps behind it.

    The header is the turn's state, because collapsed is how most readers will
    ever see this block and a header saying only "Activity" would leave a turn
    that stalled looking like one that finished. What the cut dropped is said
    there too, for the same reason.

    Cards are keyed on the item's own id, so a turn redrawn as it runs moves
    each step rather than growing a second copy of it — the same property the
    streamed timeline is built on, and the reason a plan can be edited in place
    at all.
    """
    kept = did[len(did) - _MAX_PLAN_TASKS :]
    dropped = len(did) - len(kept)
    title = turn_state(items, turn, tool_detail=True, elapsed_seconds=elapsed_seconds)
    if dropped:
        step = "step" if dropped == 1 else "steps"
        title = f"{title} …{dropped} earlier {step}, not shown."
    return {
        "type": "plan",
        "title": _truncate(title, _MAX_PLAN_TITLE),
        "tasks": [_plan_task(item) for item in kept],
    }


def _plan_task(item: Item) -> dict[str, Any]:
    """One tool call as a card inside the plan.

    Plain text, not mrkdwn: a card's title renders none, so markup passed into
    it arrives as literal underscores and backticks in front of the reader.

    Not escaped, for the same reason. This used to escape on the grounds that
    Slack asks for `&`, `<` and `>` escaped and that a tool call titled
    `Ran <!here>` would otherwise notify the channel. Measured, both are false
    here: a title sent escaped is stored and shown escaped, so every `&&` in a
    shell command reached the reader as `&amp;&amp;`, and `<!here>` is stored
    as the text it is rather than as a broadcast. A field that parses nothing
    needs nothing escaped for it.

    Slack has three states against the contract's four, and `declined` is not
    an error — the call did what it was told, and what it was told was no. The
    status says only that the step is over; which of the two it was is carried
    by the same glyph the text fallback uses. `failed` is marked too, because
    a collapsed plan shows its cards without a status anywhere a reader can see
    at a glance.

    What the agent said is a card as well, because a card is the only thing
    this block holds. It is marked `SAID_MARKER` for the same reason it is
    everywhere else, and it is settled rather than running: a sentence has no
    outcome to report and nothing about it is still being worked on once the
    turn has moved past it.

    Slack draws a settled card with a check, which beside a sentence is the one
    thing the marker exists to deny. There is no fourth status to reach for —
    Slack has three and the other two are a spinner and an error, both of which
    say something worse — so a remark carries a `comment` glyph and a call
    carries `code`, which is what the glyph column does on every other platform.
    The marker stays in the title behind it as the same distinction in text.

    A remark is drawn as its detail rather than as its title: the title is
    hidden, and the prose sits at the top of the card where a reader meets it
    whole instead of meeting a one-line preview of it. The title is still
    written, because hiding it is the card's choice and a client that does not
    honour that should find a sentence there rather than nothing.

    The prose keeps the markdown the agent wrote. Slack renders none of it in
    this slot, so asterisks and backticks arrive literally — which is readable,
    and is less lossy than stripping the marks out and leaving a reader unable
    to tell a code span from a word.
    """
    if item.kind == "user-message":
        excerpt = " ".join(item.text.split()) or "(attachment)"
        return {
            "task_id": _task_id(item.item_id),
            "title": _truncate(f"{STEERED_MARKER}: {excerpt}", _MAX_PLAN_TASK_TITLE),
            "icon": {"type": "icon", "name": _SAID_ICON},
            "status": "complete",
        }
    if item.kind == "assistant-message":
        preview = f"{SAID_MARKER} {' '.join(plain_text(item.text).split())}"
        return {
            "task_id": _task_id(item.item_id),
            "title": _truncate(preview, _MAX_PLAN_TASK_TITLE),
            "hide_title": True,
            "icon": {"type": "icon", "name": _SAID_ICON},
            "status": "complete",
            "details": _rich_text(_truncate_prose(item.text, _MAX_SAID_DETAILS)),
        }
    title = plain_text(item.title) if item.title else ""
    if is_subagent(item):
        # A card with an icon shows the icon in place of its status, so a
        # subagent's status is said in words.
        title = f"Subagent: {title or 'untitled'} — {subagent_state(item)}"
    elif item.status in ("failed", "declined"):
        title = f"{_ACTIVITY[item.status]} {title}".strip()
    task: dict[str, Any] = {
        "task_id": _task_id(item.item_id),
        "title": _truncate(title, _MAX_PLAN_TASK_TITLE) or "(untitled)",
        "icon": {
            "type": "icon",
            "name": _SUBAGENT_ICON if is_subagent(item) else _TOOL_ICON,
        },
        "status": _TASK_STATUS[item.status],
    }
    details = plain_text(item.text) if item.text else ""
    if details:
        task["details"] = _rich_text(_truncate_prose(details, _MAX_PLAN_TASK_DETAILS))
    return task


def _rich_text(text: str) -> dict[str, Any]:
    """Plain words in the one block shape a task card's detail will take."""
    return {
        "type": "rich_text",
        "elements": [
            {
                "type": "rich_text_section",
                "elements": [{"type": "text", "text": text}],
            }
        ],
    }


def _task_id(item_id: str) -> str:
    """The card Slack should merge an update into.

    The item's own id wherever it fits. An id longer than the whole chunk is
    allowed to be is replaced by a digest of itself, which is still the same
    string every time the same item is revised — the one property this has to
    keep, because losing it is a second card rather than a moved one.
    """
    if len(item_id) <= _MAX_TASK_ID:
        return item_id
    return hashlib.sha256(item_id.encode()).hexdigest()[:_MAX_TASK_ID]


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _truncate_prose(text: str, limit: int) -> str:
    """`text` inside `limit`, saying plainly when some of it did not fit.

    `_truncate` marks a cut with an ellipsis, which is right for a title: the
    full text sits in the detail directly below it, so nothing is lost and a
    trailing `…` reads as the preview it is. A detail has nothing below it. A
    cut there loses words, and an ellipsis on the end of a sentence is
    indistinguishable from the author's own punctuation — the reader is left
    with prose that looks complete and is not.
    """
    keep = limit - len(_TRUNCATED)
    if keep <= 0:
        return _truncate(text, limit)
    return text if len(text) <= limit else text[:keep] + _TRUNCATED


def _weigh(payload: object) -> int:
    """What `payload` costs Slack, in the bytes its own serialisation produces.

    Characters are the wrong unit and the difference is not small. The request
    body goes out with `ensure_ascii=True`, so a character outside ASCII leaves
    as a six-byte `\\uXXXX` escape: a Japanese remark costs six times what its
    length suggests, and an emoji twelve.
    """
    return len(json.dumps(payload).encode())


def _fit_details(blocks: list[dict[str, Any]], limit: int) -> None:
    """Pull card details back until `blocks` weighs less than `limit`.

    Nothing is dropped. A detail is shortened, and a shortened detail says so in
    the place the missing words would have been, so a reader who opens one is
    told rather than left with prose that looks whole. Removing the expansion
    outright is the one outcome that would say nothing at all.

    Titles are left alone. They are bounded already, they are what a reader sees
    without opening anything, and between them they cannot reach the budget —
    which is why running out of retreat here is an exception rather than a
    smaller cut: it would mean cards arriving from somewhere this was not
    written to bound.
    """
    if _weigh(blocks) <= limit:
        return
    details = [
        element
        for block in blocks
        if block.get("type") == "plan"
        for task in block["tasks"]
        if "details" in task
        for element in [task["details"]["elements"][0]["elements"][0]]
        if element["type"] == "text"
    ]
    for budget in _DETAIL_RETREAT:
        for element in details:
            element["text"] = _truncate_prose(element["text"], budget)
        if _weigh(blocks) <= limit:
            return
    raise ValueError(
        f"A turn drew {len(details)} card details into {_weigh(blocks)} bytes, over "
        f"the {limit} Slack will take even with every one cut to "
        f"{_DETAIL_RETREAT[-1]} characters."
    )


def _fit_line(text: str, limit: int) -> str:
    """`_fit` for a value written on one line of its own.

    Every line break folds to a space, so a title or a label cannot start a
    line that reads as one of the options or the footer written below it."""
    return _fit(" ".join(text.splitlines()), limit)


def _quoted(text: str) -> str:
    """`text` as a mrkdwn quote, every line of it.

    Slack quotes only the line a `>` starts, so a multi-line value quoted once
    would carry on below the quote as if this had written it."""
    return "\n".join(f"> {line}" for line in text.splitlines())


def _fit(text: str, limit: int) -> str:
    """Escape `text` for mrkdwn and keep the result inside `limit`.

    The cut is made on the source, never on the escaped form: slicing after
    escaping can leave half an entity behind, and Slack shows the reader a
    literal `&am`. Escaping only ever lengthens a string, so the longest prefix
    that still fits can be found on the source and escaped whole.
    """
    escaped = escape_mrkdwn(text)
    if len(escaped) <= limit:
        return escaped
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(escape_mrkdwn(text[:middle])) + 1 <= limit:
            low = middle
        else:
            high = middle - 1
    return escape_mrkdwn(text[:low]) + "…"
