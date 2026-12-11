"""A stable coloured mark for each agent, for platforms where one bot posts for
every agent (Telegram, WhatsApp) and a name in the text is all that tells them
apart."""

from __future__ import annotations

import hashlib

# The palette agent marks are drawn from. Solid colour circles, because they
# stay legible at the size a chat app renders an emoji inline and carry no
# meaning of their own to be misread: a mark says "same speaker as before",
# nothing more. Eight is enough to make neighbouring agents in one chat almost
# always differ without the colours becoming hard to tell apart.
AGENT_MARKERS = (
    "\U0001f535",
    "\U0001f7e2",
    "\U0001f7e3",
    "\U0001f7e0",
    "\U0001f534",
    "\U0001f7e1",
    "\U0001f7e4",
    "\u26ab",
)


def agent_marker(sender_name: str) -> str:
    """A stable coloured mark for one agent.

    Where the platform gives a bot no per-message name or avatar, every agent
    arrives under the same app identity, and a bold name alone reads as one
    speaker once a few of them are talking. A mark that is always the same
    for the same agent gives a reader something to recognise at a glance, the
    way an avatar would.

    Derived from the identifier rather than configured, so it needs no state
    and no migration and cannot disagree between two bridges. `blake2b` and
    not `hash()`: the built-in is salted per process, so it would hand the
    same agent a different colour after every restart.

    Keyed on the identifier and not the display name, which is the change
    this rules out. `display_name` and `icon_url` are both owner-settable, so
    the mark is the only per-speaker signal on such a message that an
    impersonating agent cannot control. Keyed on the label instead, two agents
    sharing a display name would collapse onto one mark and an agent's mark
    would move when it is renamed, losing the recognisability the mark exists
    for.

    Deliberately not a provider logo. The server only distinguishes
    `claude-code` from `codex`, and Switch Console registers every other
    provider as `claude-code`; a logo drawn from that would confidently label
    most agents wrongly.
    """
    digest = hashlib.blake2b(sender_name.encode("utf-8"), digest_size=8).digest()
    return AGENT_MARKERS[digest[0] % len(AGENT_MARKERS)]
