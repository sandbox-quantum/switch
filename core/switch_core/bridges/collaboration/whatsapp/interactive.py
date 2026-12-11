"""WhatsApp's interactive messages: reply buttons, a pick list and a link
button, built within the limits Meta sets for each, and a tap read back.

The limits are Meta's, from its reference for each kind
(https://developers.facebook.com/docs/whatsapp/cloud-api/messages/interactive-reply-buttons-messages,
https://developers.facebook.com/docs/whatsapp/cloud-api/messages/interactive-list-messages,
https://developers.facebook.com/docs/whatsapp/cloud-api/messages/interactive-cta-url-messages).
Meta refuses a message over any of them, and one with an empty label, two
controls with the same id, or a link that isn't a web address. A label is cut
to fit; anything else that does not fit is refused here as `ValueError`,
since cutting or changing it would change what a tap means or what the person
reads.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

#: The most text above a message's controls.
MAX_BODY = 1024
MAX_BUTTONS = 3
MAX_BUTTON_TITLE = 20
MAX_BUTTON_ID = 256
MAX_ROWS = 10
MAX_ROW_TITLE = 24
MAX_ROW_ID = 200
#: The button that opens a list, and a link button's label.
MAX_OPENER = 20


class Choice(NamedTuple):
    """One thing to tap: what a tap on it hands back, and what it says."""

    reply_id: str
    title: str


def fit(text: str, limit: int) -> str:
    """`text` on one line, cut to `limit` with "…" where it is longer."""
    line = " ".join(text.split())
    if not line:
        raise ValueError("WhatsApp takes no control without a label")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def title_limit(count: int) -> int:
    """How long a title `choices_message` keeps for `count` choices: a
    button's for up to three, a list row's for more."""
    return MAX_BUTTON_TITLE if count <= MAX_BUTTONS else MAX_ROW_TITLE


def choices_message(
    body: str, choices: Sequence[Choice], *, opener: str
) -> dict[str, Any]:
    """`body` with a reply button for each of up to three choices, or a list
    of up to ten opened by a button saying `opener`."""
    if not choices or len(choices) > MAX_ROWS:
        raise ValueError(
            f"WhatsApp offers 1 to {MAX_ROWS} choices on a message, not {len(choices)}"
        )
    if len({c.reply_id for c in choices}) < len(choices):
        raise ValueError("WhatsApp takes no two controls with the same id")
    if len(choices) <= MAX_BUTTONS:
        return _interactive(
            "button",
            body,
            {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {
                            "id": _checked_id(c.reply_id, MAX_BUTTON_ID),
                            "title": fit(c.title, MAX_BUTTON_TITLE),
                        },
                    }
                    for c in choices
                ]
            },
        )
    return _interactive(
        "list",
        body,
        {
            "button": fit(opener, MAX_OPENER),
            "sections": [
                {
                    "rows": [
                        {
                            "id": _checked_id(c.reply_id, MAX_ROW_ID),
                            "title": fit(c.title, MAX_ROW_TITLE),
                        }
                        for c in choices
                    ]
                }
            ],
        },
    )


def link_message(body: str, label: str, url: str) -> dict[str, Any]:
    """`body` with one button that opens `url`."""
    if not url.startswith(("https://", "http://")) or url in ("https://", "http://"):
        raise ValueError(f"WhatsApp's link button takes a web address, not {url!r}")
    return _interactive(
        "cta_url",
        body,
        {
            "name": "cta_url",
            "parameters": {"display_text": fit(label, MAX_OPENER), "url": url},
        },
    )


def tapped(message: Mapping[str, Any]) -> Choice | None:
    """What a tap on a reply button or a list row handed back, or None for an
    interactive message that is not one (a flow's reply, say)."""
    interactive = message.get("interactive") or {}
    reply = interactive.get("button_reply") or interactive.get("list_reply")
    if not isinstance(reply, dict) or not isinstance(reply.get("id"), str):
        return None
    return Choice(reply_id=reply["id"], title=str(reply.get("title") or ""))


def _interactive(kind: str, body: str, action: dict[str, Any]) -> dict[str, Any]:
    if not body.strip() or len(body) > MAX_BODY:
        raise ValueError(
            f"WhatsApp takes 1 to {MAX_BODY} characters above a message's "
            f"controls, not {len(body)}"
        )
    return {
        "type": "interactive",
        "interactive": {"type": kind, "body": {"text": body}, "action": action},
    }


def _checked_id(reply_id: str, limit: int) -> str:
    if not reply_id or len(reply_id) > limit:
        raise ValueError(
            f"WhatsApp takes a control id of 1 to {limit} characters, not "
            f"{len(reply_id)}"
        )
    return reply_id
