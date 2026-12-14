"""Bidirectional emoji normalization for inbound & outbound message reactions.

Agents, humans, and workflow triggers can reference either a Unicode emoji
(e.g. ``🔵``, ``🔄``, ``✅``) or a Slack/Mattermost shortcode (e.g.
``large_blue_circle``, ``:arrows_counterclockwise:``, ``+1::skin-tone-2``).

This module is the single source of truth shared by:
- Slack & Mattermost outbound APIs (shortcode without colons, e.g. ``arrows_counterclockwise``)
- Discord & Switch Web/Console UI (canonical Unicode glyph, e.g. ``🔄``)
- Workflow reaction trigger matching (``room_triggers.canonicalize_reaction``)
"""

from __future__ import annotations

_EMOJI_MODIFIERS: tuple[str, ...] = (
    "\ufe0f",
    "\ufe0e",
    "\U0001f3fb",
    "\U0001f3fc",
    "\U0001f3fd",
    "\U0001f3fe",
    "\U0001f3ff",
)

# Canonical table: (slack_shortcode, canonical_unicode, alias_shortcodes, alias_unicodes)
_CANONICAL_EMOJIS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    # Status circles (PR triage, severity, traffic lights)
    ("large_blue_circle", "🔵", ("blue_circle",), ()),
    ("large_yellow_circle", "🟡", ("yellow_circle",), ()),
    ("red_circle", "🔴", ("large_red_circle",), ()),
    ("large_green_circle", "🟢", ("green_circle",), ()),
    ("large_orange_circle", "🟠", ("orange_circle",), ()),
    ("large_purple_circle", "🟣", ("purple_circle",), ()),
    ("white_circle", "⚪", (), ()),
    ("black_circle", "⚫", (), ()),
    # Core workflow / triage / review actions
    (
        "arrows_counterclockwise",
        "🔄",
        ("repeat", "refresh", "reload", "counterclockwise_arrows_button"),
        ("🔁",),
    ),
    ("eyes", "👀", (), ()),
    (
        "rotating_light",
        "🚨",
        ("siren", "alarm", "police_car_light"),
        (),
    ),
    ("white_check_mark", "✅", ("check", "check_mark_button"), ()),
    ("ballot_box_with_check", "☑️", (), ("☑",)),
    ("heavy_check_mark", "✔️", (), ("✔",)),
    ("x", "❌", ("cross_mark",), ()),
    ("no_entry_sign", "🚫", ("prohibited",), ()),
    ("no_entry", "⛔", (), ()),
    ("warning", "⚠️", (), ("⚠",)),
    ("camera_with_flash", "📸", ("camera",), ("📷",)),
    ("thumbsup", "👍", ("+1", "thumbs_up", "like"), ()),
    ("thumbsdown", "👎", ("-1", "thumbs_down"), ()),
    ("fire", "🔥", (), ()),
    ("rocket", "🚀", (), ()),
    ("tada", "🎉", ("party_popper",), ()),
    ("bulb", "💡", (), ()),
    ("lock", "🔒", (), ()),
    ("pushpin", "📌", ("pin",), ()),
    ("hourglass_flowing_sand", "⏳", (), ()),
    ("hourglass", "⌛", (), ()),
    ("pray", "🙏", ("folded_hands",), ()),
    ("heart", "❤️", ("red_heart", "love"), ("❤", "♥️", "♥")),
    ("speech_balloon", "💬", (), ()),
    ("label", "🏷️", (), ("🏷",)),
    ("test_tube", "🧪", (), ()),
    ("shield", "🛡️", (), ("🛡",)),
    ("zap", "⚡", (), ()),
    ("memo", "📝", (), ()),
    ("mag", "🔍", ("magnifying_glass",), ()),
    ("mag_right", "🔎", (), ()),
    ("bug", "🐛", (), ()),
    ("wrench", "🔧", (), ()),
    ("bell", "🔔", (), ()),
    ("bookmark", "🔖", (), ()),
    ("sos", "🆘", (), ()),
    ("question", "❓", ("grey_question",), ("❔",)),
    ("thinking_face", "🤔", ("thinking",), ()),
    ("clap", "👏", (), ()),
    ("joy", "😂", ("laugh", "laughing"), ()),
    ("wave", "👋", (), ()),
    ("star", "⭐", (), ()),
    ("sparkles", "✨", (), ()),
    ("raised_hands", "🙌", (), ()),
    ("100", "💯", (), ()),
    ("muscle", "💪", (), ()),
    ("ok_hand", "👌", (), ()),
    ("alarm_clock", "⏰", (), ()),
    ("clipboard", "📋", (), ()),
    ("dart", "🎯", (), ()),
    ("octagonal_sign", "🛑", ("stop_sign",), ()),
    ("construction", "🚧", (), ()),
    ("brain", "🧠", (), ()),
    ("robot_face", "🤖", ("robot",), ()),
)


def _strip_modifiers(value: str) -> str:
    stripped = value
    for mod in _EMOJI_MODIFIERS:
        stripped = stripped.replace(mod, "")
    return stripped


_UNICODE_TO_SHORTCODE: dict[str, str] = {}
_SHORTCODE_TO_UNICODE: dict[str, str] = {}
_SHORTCODE_ALIASES: dict[str, str] = {}

for _short, _glyph, _alias_shorts, _alias_glyphs in _CANONICAL_EMOJIS:
    _SHORTCODE_TO_UNICODE[_short] = _glyph
    _SHORTCODE_ALIASES[_short] = _short
    for _alias in _alias_shorts:
        _SHORTCODE_TO_UNICODE.setdefault(_alias, _glyph)
        _SHORTCODE_ALIASES.setdefault(_alias, _short)
    for _u in (_glyph, *_alias_glyphs):
        _UNICODE_TO_SHORTCODE[_u] = _short
        _stripped_u = _strip_modifiers(_u)
        if _stripped_u:
            _UNICODE_TO_SHORTCODE.setdefault(_stripped_u, _short)


def _clean_shortcode(raw: str) -> str:
    # Strip surrounding colons and Slack skin-tone suffixes (e.g. "+1::skin-tone-2").
    return raw.strip().strip(":").split("::", 1)[0].strip().lower()


def canonical_shortcode(raw: str) -> str | None:
    """Return the canonical Slack/Mattermost shortcode if ``raw`` is a known emoji."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned in _UNICODE_TO_SHORTCODE:
        return _UNICODE_TO_SHORTCODE[cleaned]
    stripped = _strip_modifiers(cleaned)
    if stripped in _UNICODE_TO_SHORTCODE:
        return _UNICODE_TO_SHORTCODE[stripped]
    short = _clean_shortcode(cleaned)
    if short in _SHORTCODE_ALIASES:
        return _SHORTCODE_ALIASES[short]
    return None


def to_slack_shortcode(raw: str) -> str:
    """Return a Slack/Mattermost reaction shortcode (without surrounding colons)."""
    known = canonical_shortcode(raw)
    if known is not None:
        return known
    return _clean_shortcode(raw)


def to_unicode_emoji(raw: str) -> str:
    """Return a canonical display/Discord Unicode emoji when known, else cleaned input."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    known = canonical_shortcode(cleaned)
    if known is not None:
        return _SHORTCODE_TO_UNICODE[known]
    # Strip stray variation selectors / skin-tone suffixes on unknown tokens so
    # Discord/UI keys don't drift on presentation variants.
    if "::skin-tone-" in cleaned:
        cleaned = cleaned.split("::", 1)[0].strip()
    return cleaned
