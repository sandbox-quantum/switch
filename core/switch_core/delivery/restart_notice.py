"""The line a room gets when a turn was cut off by its agent's host restarting.

One text and one key for whoever posts it: the agent's controller when the box
comes back (the controller route), and later Core itself for a box that never
does. Both post as the agent under the same per-agent key, so between them the
room gets it once."""

from __future__ import annotations

RESTART_NOTICE_TEXT = (
    "I was restarted while working on this and lost my reply. Please send it again."
)

# What a room is told of a turn its owner's Update stopped (`box_update_now`),
# under the same key, so the box's own line when it comes back isn't a second.
# The apps draw it on the stopped reply itself, as its last row; a bridge
# shows it as it is, in italics.
UPDATE_NOTICE_TEXT = "_Interrupted: your cloud device restarted for an update._"

# Turn ids are the controller's command ids; bounded so a key stays a key.
MAX_TURN_ID_LENGTH = 200


def restart_notice_key(turn_id: str) -> str:
    """The sender's key (`client_txn_id`) the notice for `turn_id` is posted under."""
    return f"restart:{turn_id}"
