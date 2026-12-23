"""Zulip's message text as Switch reads and writes it: mentions, uploads,
quote-replies, topic names and the length of one message."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass

from switch_core.agent_display_name import ZERO_WIDTH_SPACE

#: The topic of an agent's post that starts a conversation and says nothing
#: to name it by.
NEW_CONVERSATION_TOPIC = "Switch"
#: What an edit too long for one message ends with: the post it edits was
#: split, and an edit reaches only its first part.
EDIT_CUT_MARKER = "\n\n*… cut to fit one Zulip message.*"

# A file a person attached, as Zulip writes its link into the message.
_UPLOAD_LINK = re.compile(r"\[([^\]]*)\]\(/user_uploads/([^)\s]+)\)")
# What follows `/user_uploads/` in a link Zulip writes: the realm id, one or
# more random segments, and the file's sanitised name. The web app's uploads
# name a file in ASCII, percent-encoded; an upload through the API (a mobile
# or terminal client, a bot, the email gateway) keeps its name's letters in
# any script, written as they are. The bot fetches it with its own
# credentials, so nothing that could step out of `/api/v1/user_uploads/` is
# accepted: no `.` or `..` segment, query or fragment, no slash, backslash or
# control character, and no percent-encoded dot, slash, backslash or control
# character.
UPLOAD_PATH = re.compile(
    r"\d{1,20}/(?:[A-Za-z0-9_-]{1,128}/){1,4}(?!\.{1,2}$)"
    r"(?:[\w.~+-]|%(?![01]|2[EeFf]|5[Cc])[0-9A-Fa-f]{2}){1,255}"
)
# A line opening or closing a fenced block: ``` or ~~~, with anything after.
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
# The start of a line that opens a block: anything after text on the same
# line reads as part of that text.
_BLOCK_START = re.compile(
    r"(?: {0,3}(?:#{1,6}(?:[ \t]|$)|[-*+][ \t]|\d{1,9}[.)][ \t]|>|\||`{3}|~{3}))"
    r"| {4}|\t"
)
# The mentions a line opens with: `@**name**`, `@_**name**`, `@*group*` and a
# plain `@name`, defused or not, with the commas or colons after them.
_LEADING_MENTIONS = re.compile(
    rf"^(?:[\s,:;]*@{ZERO_WIDTH_SPACE}?_?(?:\*\*[^*]+\*\*|\*[^*]+\*|[\w.-]+))+[\s,:;]*"
)
# A link, whose target may hold one level of parentheses, as Wikipedia's do.
# Its label holds no bracket: a `[` before it is text, as Zulip shows it.
_LINK = re.compile(r"\[([^\[\]]*)\]\((?:[^()\s]|\([^()\s]*\))*\)")
_SENTENCE_END = re.compile(r"[.!?](?= )")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# `@**name**` and `@_**name**` (silent), each optionally `|user_id`, and
# `@**|user_id**`, by id alone, as Switch writes a mention: the name is then
# empty. A name may hold `|`, but Zulip lets none end in `|` and digits.
_MENTION = re.compile(r"@(_?)\*\*(?=[^*])([^*]*?)(?:\|(\d+))?\*\*")
# What marks a line as a block, at its start: a heading, a quote, or a list
# item, any of them nested.
_BLOCK_MARKERS = re.compile(
    r"^(?:[ \t]{0,3}(?:>[ \t]?|(?:#{1,6}|[-*+]|\d{1,9}[.)])(?:[ \t]+|$)))+"
)
# The start of a table row: what follows, up to its closing bar, is its cells.
_TABLE_ROW = re.compile(r" {0,3}\|")
# Zulip's own emphasis and strikethrough (`zerver/lib/markdown`): `*` and `~`
# only, never `_`, which Zulip shows as written.
_STRONG_EMPHASIS = re.compile(r"(\*\*\*)(?!\s+)([^\*^\n]+)(?<!\s)\*\*\*")
_STRONG = re.compile(r"(\*\*)([^\n]+?)\1")
_EMPHASIS = re.compile(r"(\*)(?!\s+)([^\*^\n]+)(?<!\s)\*")
_STRIKETHROUGH = re.compile(r"(?<!~)(\~\~)([^~\n]+?)(\~\~)(?!~)")
# A terminal's colour and cursor codes, as a tool's output carries them.
_TERMINAL_CODE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# A line of Markdown punctuation and nothing else: a rule, a table's
# delimiter row, a lone marker.
_MARKUP_ONLY = re.compile(r"[\s*_~`#>|:=+-]*")
# Characters Zulip takes in a topic that show nothing there.
_INVISIBLE = frozenset({ZERO_WIDTH_SPACE, "\u2060", "\ufeff"})
# Topic names Zulip takes for general chat (`Addressee.for_stream_id`).
_GENERAL_CHAT_NAMES = frozenset({"general chat", "(no topic)"})
# The `@` of a mention that notifies: `@**Name**` for a person, `@*group*` for
# everyone in a user group. The silent `@_**name**` notifies nobody, and the
# channel-wide ones are `defuse_mass_mentions`'s.
_NOTIFYING_MENTION = re.compile(
    r"@(?=\*)(?!\*\*(?:all|everyone|stream|channel|topic)\*\*)", re.IGNORECASE
)
_MASS_MENTION = re.compile(
    r"@_?\*\*(all|everyone|stream|channel|topic)\*\*", re.IGNORECASE
)
# What may stand before the `@` of an `@name` written as a mention: what
# Zulip allows before its own mentions except a `/`, which puts the `@` in a
# URL's path.
_BEFORE_MENTION = r"(?<![^\s'\"(\{\[<])"
# What a name runs on into, making it part of a longer word: a letter, a
# digit, `_` or `-`, or a `.` and one of those.
_RUNS_ON = r"(?:[\w-]|\.\w)"
# What `mention_people` leaves as written in a line of prose: inline code, a
# link's target and a URL.
_NOT_PROSE = re.compile(
    rf"{_INLINE_CODE.pattern}"
    r"|\]\((?:[^()\s]|\([^()\s]*\))*\)"
    r"|[A-Za-z][A-Za-z0-9+.-]*://\S+"
)
# A link to a message in a channel, as quote-and-reply writes it: the
# channel's id (with its name after a dash), the topic, and the message.
_MESSAGE_LINK = re.compile(
    r"#narrow/(?:channel|stream)/(\d+)(?:-[^/\s)]*)?/topic/[^/\s)]*/(?:near|with)/(\d+)"
)


def mentioned_names(content: str) -> list[str]:
    """The names `content` mentions people by; a mention by id alone names
    nobody here."""
    names = (match.group(2).strip() for match in _MENTION.finditer(content))
    return [name for name in names if name]


def translate_inbound(raw: str, named: Callable[[str, int | None, bool], str]) -> str:
    """Zulip's mentions as the `@name` Switch addresses agents by, and each
    link to a file the message attaches (`upload_links`) as the file's name:
    the file goes with the message, and the link opens only in Zulip.

    `named` gives what a mention reads as, from the name and user id it was
    written with (None for a mention by name alone, and "" for one by id
    alone) and whether it is silent (`@_**…**`): an agent's bot stands for
    the agent, whatever the bot is called."""
    linked = "\n".join(
        _outside_inline_code(line, _named_uploads) if prose else line
        for line, prose in _walk(raw)
    )
    return _MENTION.sub(
        lambda match: named(
            match.group(2),
            int(match.group(3)) if match.group(3) is not None else None,
            match.group(1) == "_",
        ),
        linked,
    )


def _named_uploads(text: str) -> str:
    return _UPLOAD_LINK.sub(
        lambda match: match.group(1) or match.group(2).rsplit("/", 1)[-1], text
    )


def _outside_inline_code(line: str, change: Callable[[str], str]) -> str:
    """`line` with `change` applied to all but its inline code."""
    pieces: list[str] = []
    at = 0
    for code in _INLINE_CODE.finditer(line):
        pieces.append(change(line[at : code.start()]))
        pieces.append(code.group(0))
        at = code.end()
    pieces.append(change(line[at:]))
    return "".join(pieces)


def _walk(content: str) -> Iterator[tuple[str, bool]]:
    """Each line of `content`, and whether it is the message's own prose:
    not in a fenced block (quotes are fenced `quote` blocks in Zulip) and not
    a `>` quoted line."""
    fence: str | None = None
    for line in content.split("\n"):
        opened = _FENCE.match(line)
        if fence is not None:
            if (
                opened
                and opened.group(1)[0] == fence[0]
                and len(opened.group(1)) >= len(fence)
            ):
                fence = None
            yield line, False
            continue
        if opened:
            fence = opened.group(1)
            yield line, False
            continue
        yield line, not line.lstrip().startswith(">")


def defuse_mentions(content: str, own_mention: str) -> str:
    """Every notifying `@**Name**` and `@*group*` in `content` shown as written
    without notifying anyone, except `own_mention`, the bot's own."""
    pieces = content.split(own_mention) if own_mention else [content]
    return own_mention.join(
        _NOTIFYING_MENTION.sub("@" + ZERO_WIDTH_SPACE, piece) for piece in pieces
    )


def defuse_mass_mentions(text: str) -> str:
    """`@**all**` and its kin as text, so a relayed post notifies nobody."""
    return _MASS_MENTION.sub(lambda match: f"@{ZERO_WIDTH_SPACE}{match.group(1)}", text)


@dataclass(frozen=True)
class PeoplePattern:
    """What `mention_people` looks for. Each of its groups is one way a name
    is written, and `names[n - 1]` the name group `n` stands for."""

    pattern: re.Pattern[str]
    names: tuple[str, ...]


def people_pattern(spellings: Mapping[str, Collection[str]]) -> PeoplePattern:
    """`@` and a name, ignoring case, where Zulip would read a mention, from
    each name in `spellings` and the ways it is written. A spelling is
    matched as it is, not as a lowercased key: `İpek`'s lowercase is longer
    and would match nothing anyone types. The longest is tried first, since
    a Zulip name can hold spaces: `@Ann Lee` is Ann Lee, not Ann. A name
    that runs on is no one's: `@Ann-Marie` is not Ann, and `@Ann Lee-Smith`
    neither Ann Lee nor Ann."""
    written = sorted(
        ((spelling, name) for name, ways in spellings.items() for spelling in ways),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    if not written:
        return PeoplePattern(pattern=re.compile(r"(?!)"), names=())
    every = "|".join(re.escape(spelling) for spelling, _ in written)
    groups = "|".join(f"({re.escape(spelling)})" for spelling, _ in written)
    return PeoplePattern(
        pattern=re.compile(
            rf"{_BEFORE_MENTION}@(?!(?:{every}){_RUNS_ON})(?:{groups})",
            re.IGNORECASE,
        ),
        names=tuple(name for _, name in written),
    )


def mention_people(
    content: str, people: PeoplePattern, mention: Callable[[str], str | None]
) -> str:
    """`content` with each `@name` `people` finds in the message's own prose,
    outside inline code, a link's target or a URL, written as
    `mention(name)`, or as it was where that is None."""

    def in_prose(line: str) -> str:
        kept = [found.span() for found in _NOT_PROSE.finditer(line)]

        def mentioned(match: re.Match[str]) -> str:
            if any(start <= match.start() < end for start, end in kept):
                return match.group(0)
            assert match.lastindex is not None
            return mention(people.names[match.lastindex - 1]) or match.group(0)

        return people.pattern.sub(mentioned, line)

    return "\n".join(
        in_prose(line) if prose else line for line, prose in _walk(content)
    )


def outside_quotes_and_code(content: str) -> str:
    """What `content` says itself: without fenced blocks (quotes are fenced
    `quote` blocks in Zulip), `>` quoted lines or inline code."""
    return "\n".join(
        _INLINE_CODE.sub("", line) for line, prose in _walk(content) if prose
    )


@dataclass(frozen=True)
class UploadLink:
    name: str
    path: str


def upload_links(content: str) -> list[UploadLink]:
    """The files a message attaches itself, not those it quotes or shows as code."""
    return [
        UploadLink(name=name, path=path)
        for name, path in _UPLOAD_LINK.findall(outside_quotes_and_code(content))
    ]


# Anything that may name a Zulip upload, written any way Zulip would claim it
# for the message: in a quote or code, as a whole address, with a query, or
# with the underscore percent-encoded.
_ANY_UPLOAD = re.compile(r"user(_|%5f)uploads/([^\s)\]>\"'?#]*)", re.IGNORECASE)


def uploads_named(content: str) -> set[str]:
    """Every upload `content` names anywhere, as the path after
    `/user_uploads/`; one written with the underscore encoded is named as
    written, so it never passes for a path."""
    return {
        path if sep == "_" else match.group(0)
        for match in _ANY_UPLOAD.finditer(content)
        for sep, path in [(match.group(1), match.group(2))]
    }


def quoted_message(content: str, stream_id: int) -> int | None:
    """The message a quote-and-reply in channel `stream_id` quotes, or None.

    Only a quote of a message in the same channel counts, and only when the
    message carries the quote block that quote-and-reply writes."""
    if "```quote" not in content and "~~~quote" not in content:
        return None
    for channel, message in _MESSAGE_LINK.findall(content):
        if int(channel) == stream_id:
            return int(message)
    return None


def new_topic(content: str, limit: int, named: Callable[[int], str]) -> str:
    """A topic for a post that starts a conversation: the first line of its
    own prose, else of what it quotes or shows as code, as plain text a
    Zulip topic takes as written. The mentions the line opens with are left
    out, any other reads as `@` and the name (`named` gives it for one by
    id alone), each link is its label, and the Markdown Zulip would draw is
    taken off; anything else, `_` and `#` included, is kept as it reads."""
    walked = list(_walk(content))
    lines = [line for line, prose in walked if prose] + [
        line for line, prose in walked if not prose and not _FENCE.match(line)
    ]
    for line in lines:
        words = _topic_words(line, named)
        if words:
            topic = _shortened(words, limit)
            return NEW_CONVERSATION_TOPIC if topic in _GENERAL_CHAT_NAMES else topic
    return NEW_CONVERSATION_TOPIC


def _topic_words(line: str, named: Callable[[int], str]) -> str:
    """`line` as a topic's words, or "" when it says nothing to name one by."""
    line = _TERMINAL_CODE.sub("", line)
    row = _TABLE_ROW.match(line)
    line = _cells(line[row.end() :]) if row else _BLOCK_MARKERS.sub("", line)
    line = _LINK.sub(r"\1", _LEADING_MENTIONS.sub("", line))
    line = _INLINE_CODE.sub(
        _code_text, _outside_inline_code(line, lambda text: _undrawn(text, named))
    )
    words = " ".join("".join(char for char in line if _shows(char)).split())
    return "" if _MARKUP_ONLY.fullmatch(words) else words


def _cells(row: str) -> str:
    """What is between a table row's outer bars, `row` being what follows
    its opening one."""
    row = row.rstrip()
    return row[:-1] if row.endswith("|") else row


def _undrawn(text: str, named: Callable[[int], str]) -> str:
    """`text` with its mentions as `@name` and without Zulip's emphasis."""
    text = _MENTION.sub(
        lambda mention: f"@{mention.group(2) or named(int(mention.group(3)))}", text
    )
    for drawn in (_STRONG_EMPHASIS, _STRONG, _EMPHASIS, _STRIKETHROUGH):
        text = drawn.sub(r"\2", text)
    return text


def _shows(char: str) -> bool:
    """Whether `char` is taken in a topic and shows there: Zulip refuses a
    control character, a surrogate or a non-character (`check_stream_topic`),
    and a zero-width space, word joiner or byte-order mark shows nothing."""
    code = ord(char)
    return not (
        unicodedata.category(char) in ("Cc", "Cs")
        or 0xFDD0 <= code <= 0xFDEF
        or (code & 0xFFFE) == 0xFFFE
        or char in _INVISIBLE
    )


def _shortened(words: str, limit: int) -> str:
    """`words` within `limit`: whole, else up to the last sentence that fits
    and says enough to name the topic by, else cut at a word with an
    ellipsis."""
    if len(words) <= limit:
        return words
    ends = [end.end() for end in _SENTENCE_END.finditer(words) if end.end() <= limit]
    if ends and ends[-1] >= limit // 4:
        return words[: ends[-1]]
    space = words.rfind(" ", 0, limit)
    return cut(words[:space], limit) + "…" if space > 0 else cut(words, limit)


def suffixed_topic(topic: str, mark: str, limit: int) -> str:
    """`topic` told apart from one already taken, by `mark` after it."""
    suffix = f" ({mark})"
    return cut(topic, limit - len(suffix)) + suffix


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(1, limit - 1)].rstrip() + "…"


def starts_block(text: str) -> bool:
    """Whether `text` opens with a Markdown block (a heading, list, quote,
    table, fence or indented code) that only renders at the start of a line."""
    return _BLOCK_START.match(text) is not None


def fit_edit(content: str, limit: int) -> str:
    """`content` cut visibly to one message's `limit`."""
    if len(content) <= limit:
        return content
    return content[: limit - len(EDIT_CUT_MARKER)] + EDIT_CUT_MARKER


def unmarked(text: str) -> str:
    """`text` for a place Zulip shows as written, a poll's question: its code
    spans without the backticks, which there would read as clutter."""
    return _INLINE_CODE.sub(_code_text, text)


def _code_text(span: re.Match[str]) -> str:
    """A code span's text, without the one space each side CommonMark drops."""
    fence = len(span.group(1))
    inner = span.group(0)[fence:-fence]
    if inner.startswith(" ") and inner.endswith(" ") and inner.strip():
        return inner[1:-1]
    return inner


def one_line(text: str) -> str:
    return " ".join(text.split())
