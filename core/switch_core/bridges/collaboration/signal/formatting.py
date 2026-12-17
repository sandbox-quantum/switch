"""Switch Markdown as Signal text, and Signal's offsets.

Signal sends plain text with ranges over it: text styles and mentions, each
counted in UTF-16 code units (an emoji outside the Basic Multilingual Plane
is two). signal-cli takes them as `start:length:STYLE` and
`start:length:ACI`.
"""

from __future__ import annotations

import bisect
import itertools
import re
from collections.abc import Callable, Mapping, Sequence

#: Where Signal puts a mention in the text: one object replacement character
#: per mention, which the ranges then point at.
MENTION_MARK = "\ufffc"

_STYLE_PATTERNS: list[tuple[str, str]] = [
    (r"```[^\n]*\n((?s:.*?))\n?```", "MONOSPACE"),
    (r"`([^`\n]+)`", "MONOSPACE"),
    (r"\*\*([^*\n]+)\*\*", "BOLD"),
    (r"(?<!\w)__([^_\n]+)__(?!\w)", "BOLD"),
    (r"~~([^~\n]+)~~", "STRIKETHROUGH"),
    (r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", "ITALIC"),
    (r"(?<!\w)_([^_\n]+)_(?!\w)", "ITALIC"),
]
#: Every style at once, earliest first and, where two start together, in
#: the order above: one scan finds the next run of any of them.
_ANY_STYLE = re.compile("|".join(pattern for pattern, _ in _STYLE_PATTERNS))
_STYLE_OF_GROUP = {index: style for index, (_, style) in enumerate(_STYLE_PATTERNS, 1)}

#: A bare web address, as GitHub links one: what follows it that reads as
#: punctuation or Markdown is not part of it.
_URL = re.compile(r"https?://[^\s<>`]+")
_URL_TRAILING = ".,:;!?'\"*_~"

#: How many times the text is swept for marked runs. Each sweep strips the
#: runs it finds, which can let one around them match on the next, so this
#: is how deep styles nest before the rest is left as written.
_STYLE_PASSES = 8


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
    plainly. Nothing inside a code run or a web address is taken as a
    marker, so an address arrives as it was written.

    Each sweep is one pass over the text, and there are at most
    `_STYLE_PASSES`, so a long reply costs no more than a few passes over it.
    """
    text = re.sub(r"^#{1,6}\s+", "", markdown, flags=re.MULTILINE)
    text = re.sub(r"!?\[([^\[\]\n]+)\]\((\S+?)\)", r"\1 (\2)", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    spans: list[tuple[int, int, str]] = []
    kept = _urls(text)
    for _ in range(_STYLE_PASSES):
        runs = _marked_runs(text, kept)
        if not runs:
            break
        text, spans, kept = _strip_runs(text, runs, spans, kept)
    units = _utf16_offsets(text)
    styles = [
        f"{units[s]}:{units[e] - units[s]}:{st}"
        for s, e, st in sorted(spans)
        if e > s and e <= len(text)
    ]
    return text, styles


def _urls(text: str) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    for match in _URL.finditer(text):
        end = match.end()
        while end > match.start() and (
            text[end - 1] in _URL_TRAILING
            or (
                text[end - 1] == ")"
                and text.count("(", match.start(), end)
                < text.count(")", match.start(), end)
            )
        ):
            end -= 1
        found.append((match.start(), end))
    return found


def _marked_runs(
    text: str, kept: list[tuple[int, int]]
) -> list[tuple[re.Match[str], str]]:
    """The marked runs of one sweep, left to right and apart: at each point
    the earliest run of any style, none with a marker inside a code run or a
    web address (`kept`, sorted)."""
    starts = [s for s, _ in kept]
    # The furthest any of the first n regions reaches, since they can nest.
    reach = list(itertools.accumulate((e for _, e in kept), max))

    def touches(start: int, end: int) -> bool:
        index = bisect.bisect_left(starts, end) - 1
        return index >= 0 and reach[index] > start

    runs: list[tuple[re.Match[str], str]] = []
    position = 0
    while (match := _ANY_STYLE.search(text, position)) is not None:
        group = match.lastindex
        assert group is not None
        inner_start, inner_end = match.span(group)
        if touches(match.start(), inner_start) or touches(inner_end, match.end()):
            position = match.start() + 1
            continue
        runs.append((match, _STYLE_OF_GROUP[group]))
        position = match.end()
    return runs


def _strip_runs(
    text: str,
    runs: list[tuple[re.Match[str], str]],
    spans: list[tuple[int, int, str]],
    kept: list[tuple[int, int]],
) -> tuple[str, list[tuple[int, int, str]], list[tuple[int, int]]]:
    """`text` with the markers of `runs` taken out; the ranges already found
    and the regions kept as written moved to where their text now sits, and a
    range for each run (and a region kept for each code run)."""
    removed: list[tuple[int, int]] = []
    pieces: list[str] = []
    last = 0
    for match, _ in runs:
        group = match.lastindex
        assert group is not None
        inner_start, inner_end = match.span(group)
        pieces += [text[last : match.start()], text[inner_start:inner_end]]
        removed += [(match.start(), inner_start), (inner_end, match.end())]
        last = match.end()
    pieces.append(text[last:])
    starts = [s for s, _ in removed]
    before: list[int] = [0]
    for s, e in removed:
        before.append(before[-1] + e - s)

    def moved(position: int) -> int:
        index = bisect.bisect_right(starts, position) - 1
        if index < 0:
            return position
        s, e = removed[index]
        return position - before[index] - (min(position, e) - s)

    new_spans = [(moved(s), moved(e), st) for s, e, st in spans]
    new_kept = [(moved(s), moved(e)) for s, e in kept]
    for match, style in runs:
        group = match.lastindex
        assert group is not None
        start = moved(match.span(group)[0])
        end = start + match.span(group)[1] - match.span(group)[0]
        new_spans.append((start, end, style))
        if style == "MONOSPACE":
            new_kept.append((start, end))
    new_kept.sort()
    return "".join(pieces), new_spans, new_kept


def _utf16_offsets(text: str) -> list[int]:
    """The UTF-16 offset of each index of `text`, and of its end."""
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xFFFF else 1))
    return offsets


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
