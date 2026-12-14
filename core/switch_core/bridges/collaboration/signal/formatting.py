"""Switch Markdown as Signal text, and Signal's offsets.

Signal sends plain text with ranges over it: text styles and mentions, each
counted in UTF-16 code units (an emoji outside the Basic Multilingual Plane
is two). signal-cli takes them as `start:length:STYLE` and
`start:length:ACI`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence

#: Where Signal puts a mention in the text: one object replacement character
#: per mention, which the ranges then point at.
MENTION_MARK = "\ufffc"

_STYLE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"```[^\n]*\n(.*?)\n?```", re.DOTALL), "MONOSPACE"),
    (re.compile(r"`([^`\n]+)`"), "MONOSPACE"),
    (re.compile(r"\*\*([^*\n]+)\*\*"), "BOLD"),
    (re.compile(r"__([^_\n]+)__"), "BOLD"),
    (re.compile(r"~~([^~\n]+)~~"), "STRIKETHROUGH"),
    (re.compile(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])"), "ITALIC"),
    (re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)"), "ITALIC"),
]


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def utf16_index(text: str, units: int) -> int:
    """The `str` index `units` UTF-16 code units into `text`."""
    index, counted = 0, 0
    while index < len(text) and counted < units:
        counted += 2 if ord(text[index]) > 0xFFFF else 1
        index += 1
    return index


def fit_utf16(text: str, limit: int) -> str:
    """`text`, cut to at most `limit` UTF-16 code units with an ellipsis
    where it was cut."""
    if utf16_len(text) <= limit:
        return text
    cut = utf16_index(text, limit - 1)
    while cut > 0 and utf16_len(text[:cut]) > limit - 1:
        cut -= 1
    return text[:cut].rstrip() + "…"


def to_signal_text(markdown: str) -> tuple[str, list[str]]:
    """Switch Markdown as Signal's plain text and its `textStyle` ranges.

    Signal draws bold, italic, monospace and strikethrough as ranges over the
    text, as `start:length:STYLE`. Markers are stripped and each run they
    marked becomes a range; anything else (headings, links) is written
    plainly.
    """
    text = re.sub(r"^#{1,6}\s+", "", markdown, flags=re.MULTILINE)
    text = re.sub(r"!?\[([^\]]+)\]\((\S+?)\)", r"\1 (\2)", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Strip the earliest marked run, one at a time, moving the ranges already
    # found to where their text now sits. Each pass shortens the text.
    spans: list[tuple[int, int, str]] = []
    while True:
        found: tuple[re.Match[str], str] | None = None
        for pattern, style in _STYLE_PATTERNS:
            for match in pattern.finditer(text):
                if any(
                    s <= match.start() < e for s, e, st in spans if st == "MONOSPACE"
                ):
                    continue
                if found is None or match.start() < found[0].start():
                    found = (match, style)
                break
        if found is None:
            break
        match, style = found
        opening = match.start(1) - match.start()
        closing = match.end() - match.end(1)
        inner = match.group(1)
        moved: list[tuple[int, int, str]] = []
        for s, e, st in spans:
            if s >= match.end():
                s, e = s - opening - closing, e - opening - closing
            elif s >= match.start(1) and e <= match.end(1):
                s, e = s - opening, e - opening
            elif s <= match.start() and e >= match.end():
                e -= opening + closing
            moved.append((s, e, st))
        spans = [*moved, (match.start(), match.start() + len(inner), style)]
        text = text[: match.start()] + inner + text[match.end() :]
    styles = [
        f"{utf16_len(text[:s])}:{utf16_len(text[s:e])}:{st}"
        for s, e, st in sorted(spans)
        if e > s and e <= len(text)
    ]
    return text, styles


def mark_mentions(markdown: str, people: Mapping[str, str]) -> tuple[str, list[str]]:
    """`markdown` with each `@handle` of a person in `people` (handle to
    ACI) replaced by `MENTION_MARK`, and the ACIs in the order they appear.

    A mark already in the text is not a mention of anyone, so it is written
    as the replacement character instead, which keeps the count of marks
    and mentions equal."""
    text = markdown.replace(MENTION_MARK, "\ufffd")
    if not people:
        return text, []
    pattern = re.compile(
        r"@("
        + "|".join(re.escape(h) for h in sorted(people, key=len, reverse=True))
        + r")(?!\w)"
    )
    acis: list[str] = []

    def mark(match: re.Match[str]) -> str:
        acis.append(people[match.group(1)])
        return MENTION_MARK

    return pattern.sub(mark, text), acis


def place_mentions(text: str, acis: Sequence[str]) -> list[str]:
    """The `start:length:ACI` ranges for the marks in `text`, the nth mark
    being `acis[n]`."""
    placed: list[str] = []
    found = [i for i, c in enumerate(text) if c == MENTION_MARK]
    for index, aci in zip(found, acis, strict=True):
        placed.append(f"{utf16_len(text[:index])}:1:{aci}")
    return placed


def write_mentions(
    text: str,
    mentions: Sequence[Mapping[str, object]],
    name_of: Callable[[str | None], str],
) -> str:
    """Signal's mention marks written as `@name`, `name_of` naming each
    mentioned ACI. A range that does not point at marks is left as it is."""
    ordered = sorted(
        (m for m in mentions if isinstance(m.get("start"), int)),
        key=lambda m: -int(m["start"]),  # type: ignore[call-overload]
    )
    for mention in ordered:
        start = int(mention["start"])  # type: ignore[call-overload]
        length = mention.get("length")
        length = length if isinstance(length, int) and length > 0 else 1
        index = utf16_index(text, start)
        end = utf16_index(text, start + length)
        if text[index:end] != MENTION_MARK * (end - index) or end == index:
            continue
        uuid = mention.get("uuid")
        text = f"{text[:index]}@{name_of(uuid if isinstance(uuid, str) else None)}{text[end:]}"
    return text


def split_message(text: str, limit: int) -> list[str]:
    """`text` in pieces of at most `limit`, cut at the latest paragraph,
    line, sentence or word boundary."""
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for boundary in ("\n\n", "\n", ". ", " "):
            found = window.rfind(boundary)
            if found > limit // 2:
                cut = found + len(boundary)
                break
        if cut <= 0:
            cut = limit
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        pieces.append(rest)
    return pieces
