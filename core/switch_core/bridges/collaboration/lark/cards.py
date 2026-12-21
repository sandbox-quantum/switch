"""Lark cards, for a turn's status and for the requests a person answers.

Both are interactive messages in Lark's card JSON 2.0: a header naming the
agent, the body as one Markdown element, and for a request a button per
option. Every card declares itself shared (`update_multi`), which is what lets
the bridge redraw it for everyone who can see it — Lark refuses to update a
card for all its readers otherwise — and a card, unlike a post, can be redrawn
as often as it changes.

A press reaches the bridge as a `card.action.trigger` event carrying whatever
the button was given to carry. Here that is the card's opaque token and the
number printed beside the option, the same number a typed answer names, so
the two ways of answering mean the same thing and both are resolved against
Switch's record rather than trusted.
"""

from __future__ import annotations

from typing import Any

from switch_core.bridges.collaboration.adapter import AgentRendering
from switch_core.bridges.collaboration.session.renderers import Control

# What marks a press as one of this bridge's.
_KIND = "switch"
_ANSWER = "answer"

# Where a button's label stops being readable. The body above lists every
# option in full, so the button has only to say which one it is.
_MAX_TITLE = 60

# What a notification or the chat list shows for a card, which is otherwise
# "[Card]".
_MAX_SUMMARY = 100


def _title(control: Control) -> str:
    label = control.label.strip() or f"Option {control.position}"
    room = _MAX_TITLE - len(f"{control.position}. ")
    if len(label) > room:
        label = label[: room - 1].rstrip() + "…"
    return f"{control.position}. {label}"


def _summary(body: str) -> str:
    line = next((ln.strip() for ln in body.split("\n") if ln.strip()), "")
    for mark in ("**", "__", "`", "_", "~~"):
        line = line.replace(mark, "")
    if len(line) > _MAX_SUMMARY:
        line = line[: _MAX_SUMMARY - 1].rstrip() + "…"
    return line


def card(
    agent: AgentRendering, body: str, token: str | None, controls: list[Control]
) -> dict[str, Any]:
    """A card: who it is from, what it says, and a button per option.

    `token` is the request's, for a request card; None for a turn's status,
    which has nothing to press.
    """
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": body}]
    if token is not None:
        for control in controls:
            elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": _title(control)},
                    "type": "default",
                    "width": "fill",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                _KIND: _ANSWER,
                                "token": token,
                                "position": str(control.position),
                            },
                        }
                    ],
                }
            )
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "summary": {"content": _summary(body) or agent.field_label},
        },
        "header": {
            "title": {"tag": "plain_text", "content": agent.field_label},
            "template": "blue",
        },
        "body": {"elements": elements},
    }


def read_press(value: object) -> tuple[str, int] | None:
    """The card token and option number a press names, or None if not ours.

    Read as strictly as it is written, and trusted no further than its shape:
    the token is resolved against the stored card and the number against the
    form that card was posted with.
    """
    if not isinstance(value, dict) or value.get(_KIND) != _ANSWER:
        return None
    token = value.get("token")
    position = value.get("position")
    if isinstance(position, str) and position.isdigit():
        position = int(position)
    if not isinstance(token, str) or not token:
        return None
    if isinstance(position, bool) or not isinstance(position, int) or position < 1:
        return None
    return token, position
