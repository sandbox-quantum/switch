"""Zulip's message text as Switch reads and writes it: mentions, uploads,
quote-replies, topic names and the length of one message."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass

from switch_core.agent_display_name import ZERO_WIDTH_SPACE

#: The topic of an agent's post that starts a conversation and says nothing
#: to name it by.
NEW_CONVERSATION_TOPIC = "Switch"
#: What an edit too long for one message ends with: the post it edits was
#: split, and an edit reaches only its first part.
EDIT_CUT_MARKER = "\n\n_… cut to fit one Zulip message._"

# A file a person attached, as Zulip writes its link into the message.
_UPLOAD_LINK = re.compile(r"\[([^\]]*)\]\(/user_uploads/([^)\s]+)\)")
# What follows `/user_uploads/` in a link Zulip writes: the realm id, one or
# more random segments, and the file's sanitised, percent-encoded name. The
# bot fetches it with its own credentials, so nothing that could step out of
# `/api/v1/user_uploads/` is accepted: no `.` or `..` segment, query or
# fragment, and no percent-encoded dot, slash, backslash or control character.
UPLOAD_PATH = re.compile(
    r"\d{1,20}/(?:[A-Za-z0-9_-]{1,128}/){1,4}(?!\.{1,2}$)"
    r"(?:[A-Za-z0-9._~+-]|%(?![01]|2[EeFf]|5[Cc])[0-9A-Fa-f]{2}){1,255}"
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
# plain `@name`, defused or not.
_LEADING_MENTIONS = re.compile(
    rf"^(?:\s*@{ZERO_WIDTH_SPACE}?_?(?:\*\*[^*]+\*\*|\*[^*]+\*|[\w.-]+))+\s*"
)
_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*\)")
_SENTENCE_END = re.compile(r"[.!?](?= )")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# `@**name**` and `@_**name**` (silent), each optionally `|user_id`.
_MENTION = re.compile(r"@_?\*\*([^*|]+)(?:\|\d+)?\*\*")
# The `@` of a mention that notifies: `@**Name**` for a person, `@*group*` for
# everyone in a user group. The silent `@_**name**` notifies nobody, and the
# channel-wide ones are `defuse_mass_mentions`'s.
_NOTIFYING_MENTION = re.compile(
    r"@(?=\*)(?!\*\*(?:all|everyone|stream|channel|topic)\*\*)", re.IGNORECASE
)
_MASS_MENTION = re.compile(
    r"@_?\*\*(all|everyone|stream|channel|topic)\*\*", re.IGNORECASE
)
# What may stand before the `@` of a mention Zulip reads as one.
_BEFORE_MENTION = r"(?<![^\s'\"(\{\[/<])"
# A link to a message in a channel, as quote-and-reply writes it: the
# channel's id (with its name after a dash), the topic, and the message.
_MESSAGE_LINK = re.compile(
    r"#narrow/(?:channel|stream)/(\d+)(?:-[^/\s)]*)?/topic/[^/\s)]*/(?:near|with)/(\d+)"
)


def mentioned_names(content: str) -> list[str]:
    return [name.strip() for name in _MENTION.findall(content)]


def translate_inbound(raw: str) -> str:
    """Zulip's mentions as the `@name` Switch addresses agents by, and each
    link to a file the message attaches (`upload_links`) as the file's name:
    the file goes with the message, and the link opens only in Zulip."""
    named = "\n".join(
        _outside_inline_code(line, _named_uploads) if prose else line
        for line, prose in _walk(raw)
    )
    return _MENTION.sub(lambda match: f"@{match.group(1)}", named)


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


def people_pattern(names: Collection[str]) -> re.Pattern[str]:
    """What `mention_people` looks for: `@` and one of `names`, ignoring case,
    where Zulip would read a mention. The longest name is tried first, since
    a Zulip name can hold spaces: `@Ann Lee` is Ann Lee, not Ann."""
    choices = "|".join(
        re.escape(name) for name in sorted(names, key=len, reverse=True) if name
    )
    return re.compile(rf"{_BEFORE_MENTION}@({choices})(?!\w)", re.IGNORECASE)


def mention_people(
    content: str, pattern: re.Pattern[str], mention: Callable[[str], str | None]
) -> str:
    """`content` with each `@name` `pattern` finds in the message's own prose,
    outside inline code, written as `mention(name)`, or as it was where that
    is None."""

    def mentioned(match: re.Match[str]) -> str:
        return mention(match.group(1)) or match.group(0)

    return "\n".join(
        _outside_inline_code(line, lambda text: pattern.sub(mentioned, text))
        if prose
        else line
        for line, prose in _walk(content)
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


def new_topic(content: str, limit: int) -> str:
    """A topic for a post that starts a conversation: its first line, plain,
    without the mentions it opens with and with each link as its label."""
    for line in content.splitlines():
        line = _LINK.sub(r"\1", _LEADING_MENTIONS.sub("", line))
        words = " ".join(re.sub(r"[*_`#>~|\[\]]", "", line).split())
        if words:
            return _shortened(words, limit)
    return NEW_CONVERSATION_TOPIC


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


def one_line(text: str) -> str:
    return " ".join(text.split())
