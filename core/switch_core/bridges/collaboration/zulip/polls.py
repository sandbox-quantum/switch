"""A request card, or the buttons of an agent's card, as a Zulip poll.

A poll is a message whose content starts with `/poll`: its first line is the
question and each line after it an option, where Zulip splits lines as
Python's `str.splitlines` does (so at form feeds, separators and the Unicode
line breaks too). Zulip strips a leading `-` or `*` and the spaces around an
option, drops blank lines, and a client hides an option that repeats another,
so a label that would come out changed, merged, split or missing would shift
every option after it: such a card stays text. A vote
names an option by its key, `canned,<index>` for the options the poll was
posted with, counted from 0.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from switch_core.bridges.collaboration.session.renderers import (
    Control,
    numbered_label,
)
from switch_core.bridges.collaboration.zulip.text import cut, one_line, unmarked
from switch_core.sessions.contract import ApprovalContent, SnapshotRequest

#: How long a poll's question may be before it is cut. Zulip sets no limit
#: but the message's own; a phone shows a question on a few lines.
QUESTION_LIMIT = 300
#: The question of the poll a link prompt is answered from
#: (`ZulipAdapter.send_direct_prompt`). Only the Switch bot's direct messages
#: are read for it, where no card's poll asks it bare: a card's poll the Switch
#: bot posts for an agent leads with the agent's name.
PROMPT_QUESTION = "Which number is Switch showing you?"
#: How much of an option a poll shows.
LABEL_LIMIT = 120


def question_of(request: SnapshotRequest) -> str:
    content = request.content
    if isinstance(content, ApprovalContent):
        return content.title
    question = content.questions[0]
    return question.title or question.prompt


def one_poll_line(text: str) -> bool:
    """Whether Zulip reads `text` as exactly one line of a poll."""
    return len(text.splitlines()) == 1


def poll_question(
    agent_label: str | None, question: str, named: Callable[[int], str]
) -> str:
    """The poll's question: the agent's name and what it asks, on one line,
    or what it asks alone where the agent's own bot posts it (`agent_label`
    None). A poll must start with `/poll`, so the name can't head the
    message. Folding whitespace also folds every line break Zulip splits at.
    A poll shows its question as written, so Markdown in it would show its
    marks; `named` gives the name of someone it mentions by id alone."""
    asked = unmarked(question, named)
    return cut(
        one_line(asked if agent_label is None else f"{agent_label}: {asked}"),
        QUESTION_LIMIT,
    )


def poll_labels(controls: list[Control]) -> list[str] | None:
    """What each option of the poll says, or None where Zulip would show
    them changed or out of order."""
    labels = [numbered_label(control, LABEL_LIMIT) for control in controls]
    if not labels:
        return None
    seen: set[str] = set()
    for label, control in zip(labels, controls, strict=True):
        if not one_poll_line(control.label) or not control.label.strip():
            return None
        if not one_poll_line(label) or label != label.strip() or label in seen:
            return None
        seen.add(label)
    return labels


def button_labels(labels: list[str]) -> list[str] | None:
    """A card's button labels as a poll's options, or None where Zulip would
    show one changed, merged, split or missing: a label on more than one
    line, blank, with spaces around it or a leading `-` or `*` Zulip strips,
    or the same as another once both are cut to `LABEL_LIMIT`."""
    if not labels:
        return None
    for label in labels:
        if (
            not one_poll_line(label)
            or not label.strip()
            or label != label.strip()
            or label[0] in "-*"
        ):
            return None
    shown = [cut(label, LABEL_LIMIT) for label in labels]
    if len(set(shown)) != len(shown):
        return None
    return shown


def poll_content(question: str, labels: list[str]) -> str:
    """The poll's message. Raises `ValueError` for a question or an option
    Zulip would read as more than one line, which would shift the options."""
    if not all(one_poll_line(line) for line in [question, *labels]):
        raise ValueError("a poll's question and options must each be one line")
    return "\n".join([f"/poll {question}", *labels])


def prompt_offer(content: str) -> tuple[list[int], int] | None:
    """The numbers a link prompt's poll offers, in its order, and how many
    options it has, or None for a message that is no such poll."""
    lines = content.splitlines()
    if len(lines) < 2 or lines[0] != f"/poll {PROMPT_QUESTION}":
        return None
    options = lines[1:]
    numbers = [int(o) for o in options if o.isascii() and o.isdecimal()]
    if not numbers:
        return None
    return numbers, len(options)


def retitle(message_id: str, question: str) -> dict[str, str]:
    """The form `POST /submessage` takes to change a poll's question, which
    only its author may do."""
    return {
        "message_id": message_id,
        "msg_type": "widget",
        "content": json.dumps({"type": "question", "question": question}),
    }


def settled_question(question: str, outcome: str) -> str:
    """A poll's question once its card is settled, followed by what became of
    it. The outcome keeps up to half of `QUESTION_LIMIT` and the question is
    cut to what is left, so a long question never cuts the outcome off."""
    suffix = f" · {cut(outcome, QUESTION_LIMIT // 2)}"
    return cut(question, QUESTION_LIMIT - len(suffix)) + suffix


@dataclass(frozen=True)
class Vote:
    voter_id: int
    position: int
    submessage_id: int


def vote_in(submessage: dict[str, Any], options: int) -> Vote | None:
    """A vote for one of the poll's own `options`, or None for anything else:
    a vote taken back, a vote on an option someone added, a new option, a
    changed question, or what the poll was made with."""
    if submessage.get("msg_type") != "widget":
        return None
    try:
        content = json.loads(str(submessage.get("content", "")))
    except ValueError:
        return None
    if not isinstance(content, dict) or content.get("type") != "vote":
        return None
    # Zulip takes `true` for 1, but its clients count no such vote.
    vote = content.get("vote")
    if vote != 1 or isinstance(vote, bool):
        return None
    key = content.get("key")
    if not isinstance(key, str) or not key.startswith("canned,"):
        return None
    index = key.removeprefix("canned,")
    # Zulip matches a vote to its option by the exact key, so `canned,01` or a
    # digit outside ASCII names no option anyone can see. Nor does a key with
    # more digits than the count of options, which is not read as a number:
    # Python refuses to read one of thousands of digits.
    if (
        not (index.isascii() and index.isdecimal())
        or len(index) > len(str(options))
        or index != str(int(index))
    ):
        return None
    if int(index) >= options:
        return None
    return Vote(
        voter_id=int(submessage["sender_id"]),
        position=int(index) + 1,
        submessage_id=int(submessage.get("submessage_id", submessage.get("id", 0))),
    )
