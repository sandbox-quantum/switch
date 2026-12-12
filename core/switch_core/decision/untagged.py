"""What happened to a person's message that tagged nobody, counted once per
message in `switch.decision.untagged` wherever the router settles it.

Every path that settles such a message counts it here, with one of
`UntaggedOutcome`, so a dashboard can say what share of untagged messages
auto-route decided, what the follow-up rules took, and what was skipped and
why.
"""

from __future__ import annotations

from typing import Literal

from switch_core.observability.catalogue import DECISION_UNTAGGED
from switch_core.observability.metrics import metrics

UntaggedOutcome = Literal[
    # Queued for the decision service.
    "decided",
    # Delivered by a follow-up rule, in a thread or the channel.
    "follow_up",
    # Delivered to the only agent of a room with one person in it.
    "one_to_one",
    # Delivered to the room's one agent (One agent mode).
    "one_agent",
    # Delivered by an opt-in room URL pattern trigger (`delivery/room_triggers.py`).
    "url_trigger",
    # Delivered by an opt-in room URL pattern trigger (e.g., GitHub PR link).
    "url_trigger",
    # Not sent for a decision: small talk ("thanks!"), no text at all, or a
    # post of files with no caption.
    "skipped_small_talk",
    "skipped_empty",
    "skipped_file_without_text",
    # Delivered to nobody: the room is in Mentions only.
    "mentions_only",
    # An auto-route room whose decisions the operator's kill switch or the
    # breaker held back, and no follow-up rule delivered it.
    "gate_closed",
]


def count_untagged(outcome: UntaggedOutcome) -> None:
    metrics().increment(DECISION_UNTAGGED, {"outcome": outcome})
