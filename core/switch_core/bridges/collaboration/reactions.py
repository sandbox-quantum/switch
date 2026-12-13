"""Bidirectional emoji normalization for outbound message reactions.

Agents can pass either a Unicode emoji (e.g. ``🔵``, ``🟡``, ``🔴``, ``✅``) or a
Slack/Mattermost shortcode (e.g. ``large_blue_circle``, ``:red_circle:``).
Adapters convert to the format their platform API expects:
- Slack & Mattermost: shortcode without colons (``large_blue_circle``)
- Discord & Switch Web/Console UI: Unicode emoji (``🔵``)
"""

from __future__ import annotations

_UNICODE_TO_SHORTCODE: dict[str, str] = {
    "🔵": "large_blue_circle",
    "🟡": "large_yellow_circle",
    "🔴": "red_circle",
    "🟢": "large_green_circle",
    "🟠": "large_orange_circle",
    "🟣": "large_purple_circle",
    "⚪": "white_circle",
    "⚫": "black_circle",
    "👀": "eyes",
    "🚨": "rotating_light",
    "✅": "white_check_mark",
    "❌": "x",
    "⚠️": "warning",
    "⚠": "warning",
    "🔥": "fire",
    "🚀": "rocket",
    "👍": "+1",
    "👎": "-1",
    "🎉": "tada",
    "💡": "bulb",
    "🔒": "lock",
    "📌": "pushpin",
    "⏳": "hourglass_flowing_sand",
    "⌛": "hourglass",
    "🙏": "pray",
    "❤️": "heart",
    "❤": "heart",
    "💬": "speech_balloon",
    "🏷️": "label",
    "🏷": "label",
    "🧪": "test_tube",
    "🛡️": "shield",
    "🛡": "shield",
    "⚡": "zap",
    "📝": "memo",
    "🔍": "mag",
}

_SHORTCODE_TO_UNICODE: dict[str, str] = {
    "large_blue_circle": "🔵",
    "blue_circle": "🔵",
    "large_yellow_circle": "🟡",
    "yellow_circle": "🟡",
    "red_circle": "🔴",
    "large_red_circle": "🔴",
    "large_green_circle": "🟢",
    "green_circle": "🟢",
    "large_orange_circle": "🟠",
    "orange_circle": "🟠",
    "large_purple_circle": "🟣",
    "purple_circle": "🟣",
    "white_circle": "⚪",
    "black_circle": "⚫",
    "eyes": "👀",
    "rotating_light": "🚨",
    "white_check_mark": "✅",
    "check": "✅",
    "x": "❌",
    "warning": "⚠️",
    "fire": "🔥",
    "rocket": "🚀",
    "+1": "👍",
    "thumbsup": "👍",
    "-1": "👎",
    "thumbsdown": "👎",
    "tada": "🎉",
    "bulb": "💡",
    "lock": "🔒",
    "pushpin": "📌",
    "hourglass_flowing_sand": "⏳",
    "hourglass": "⌛",
    "pray": "🙏",
    "heart": "❤️",
    "speech_balloon": "💬",
    "label": "🏷️",
    "test_tube": "🧪",
    "shield": "🛡️",
    "zap": "⚡",
    "memo": "📝",
    "mag": "🔍",
}


def to_slack_shortcode(raw: str) -> str:
    """Return a Slack/Mattermost reaction shortcode (without surrounding colons)."""
    cleaned = raw.strip()
    if cleaned in _UNICODE_TO_SHORTCODE:
        return _UNICODE_TO_SHORTCODE[cleaned]
    stripped_vs = cleaned.replace("\ufe0f", "")
    if stripped_vs in _UNICODE_TO_SHORTCODE:
        return _UNICODE_TO_SHORTCODE[stripped_vs]
    shortcode = cleaned.strip(":").strip().lower()
    if shortcode in _SHORTCODE_TO_UNICODE:
        unicode_val = _SHORTCODE_TO_UNICODE[shortcode]
        return _UNICODE_TO_SHORTCODE.get(unicode_val, shortcode)
    return shortcode


def to_unicode_emoji(raw: str) -> str:
    """Return a display/Discord Unicode emoji when known, else the trimmed input."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if cleaned in _UNICODE_TO_SHORTCODE:
        return cleaned
    shortcode = cleaned.strip(":").strip().lower()
    if shortcode in _SHORTCODE_TO_UNICODE:
        return _SHORTCODE_TO_UNICODE[shortcode]
    return cleaned
