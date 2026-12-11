"""Which reaction someone added to a message, for telemetry.

Platforms name a reaction two ways: by the emoji character itself (Discord,
Teams, Telegram, Mattermost's emoji picker) or by a short name (Slack's
`thumbsup`, Mattermost's `+1`). Either is read here against a table of the
common standard emoji, and only the table's name goes on the wire, with what
the reaction usually means. A standard emoji the table does not list is
`other`; a workspace's own custom emoji is `custom`, because its name is
whatever someone typed and could name anything.
"""

from __future__ import annotations

from dataclasses import dataclass

# name -> (sentiment, the platforms' short names for it, its characters).
_REACTIONS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "thumbsup": ("positive", ("+1", "thumbsup", "thumbs_up", "like"), ("👍",)),
    "thumbsdown": ("negative", ("-1", "thumbsdown", "thumbs_down"), ("👎",)),
    "heart": ("positive", ("heart", "red_heart", "love"), ("❤️", "❤", "♥️")),
    "tada": ("positive", ("tada", "party_popper"), ("🎉",)),
    "joy": ("positive", ("joy", "laugh", "laughing"), ("😂", "😆", "🤣")),
    "smile": (
        "positive",
        ("smile", "smiley", "grinning", "slightly_smiling_face"),
        ("😄", "😃", "😀", "🙂", "😊"),
    ),
    "clap": ("positive", ("clap",), ("👏",)),
    "raised_hands": ("positive", ("raised_hands",), ("🙌",)),
    "pray": ("positive", ("pray", "folded_hands"), ("🙏",)),
    "fire": ("positive", ("fire",), ("🔥",)),
    "rocket": ("positive", ("rocket",), ("🚀",)),
    "100": ("positive", ("100",), ("💯",)),
    "star": (
        "positive",
        ("star", "star2", "sparkles", "star_struck"),
        ("⭐", "🌟", "✨", "🤩"),
    ),
    "muscle": ("positive", ("muscle",), ("💪",)),
    "ok_hand": ("positive", ("ok_hand",), ("👌",)),
    "check": (
        "positive",
        ("white_check_mark", "heavy_check_mark", "ballot_box_with_check", "check"),
        ("✅", "✔️", "✔", "☑️"),
    ),
    "eyes": ("neutral", ("eyes",), ("👀",)),
    "thinking": ("neutral", ("thinking_face", "thinking"), ("🤔",)),
    "wave": ("neutral", ("wave",), ("👋",)),
    "bulb": ("neutral", ("bulb",), ("💡",)),
    "question": ("neutral", ("question", "grey_question"), ("❓", "❔")),
    "hourglass": ("neutral", ("hourglass", "hourglass_flowing_sand"), ("⏳", "⌛")),
    "surprised": (
        "neutral",
        ("surprised", "open_mouth", "astonished", "hushed"),
        ("😮", "😲", "😯"),
    ),
    "x": ("negative", ("x", "heavy_multiplication_x", "no_entry"), ("❌", "✖️", "⛔")),
    "warning": ("negative", ("warning",), ("⚠️", "⚠")),
    "confused": (
        "negative",
        ("confused", "face_with_raised_eyebrow", "neutral_face"),
        ("😕", "🤨", "😐"),
    ),
    "cry": ("negative", ("cry", "sob", "sad", "disappointed"), ("😢", "😭", "😞")),
    "rage": ("negative", ("rage", "angry"), ("😡", "😠")),
    "facepalm": (
        "negative",
        ("facepalm", "man-facepalming", "woman-facepalming"),
        ("🤦",),
    ),
}

REACTIONS: tuple[str, ...] = (*_REACTIONS, "other", "custom")
SENTIMENTS: tuple[str, ...] = ("positive", "negative", "neutral", "unknown")


@dataclass(frozen=True)
class Reaction:
    name: str
    sentiment: str


_BY_SHORT_NAME = {
    short: name for name, (_, shorts, _) in _REACTIONS.items() for short in shorts
}
_BY_CHARACTER = {
    char: name for name, (_, _, chars) in _REACTIONS.items() for char in chars
}

# What a skin tone or presentation selector adds to an emoji, which says
# nothing about which reaction it is.
_MODIFIERS = (
    "️",
    "︎",
    "\U0001f3fb",
    "\U0001f3fc",
    "\U0001f3fd",
    "\U0001f3fe",
    "\U0001f3ff",
)


def reaction_of(raw: str, *, custom: bool) -> Reaction:
    """The reaction a platform named `raw`, by short name (`thumbsup`,
    `:+1:`, `+1::skin-tone-2`) or by character. `custom` says the platform
    marked it as one of the workspace's own emoji."""
    if custom:
        return Reaction("custom", "unknown")
    text = raw.strip()
    short = text.strip(":").split("::", 1)[0].lower()
    if short in _BY_SHORT_NAME:
        name = _BY_SHORT_NAME[short]
        return Reaction(name, _REACTIONS[name][0])
    char = text
    for modifier in _MODIFIERS:
        char = char.replace(modifier, "")
    for candidate in (text, char):
        if candidate in _BY_CHARACTER:
            name = _BY_CHARACTER[candidate]
            return Reaction(name, _REACTIONS[name][0])
    return Reaction("other", "unknown")
