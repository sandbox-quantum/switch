"""Text between Lark and Switch: reading a message, and fitting one to send.

Lark hands a bot each message as JSON whose shape depends on its type. A plain
`text` message is one string with `@_user_1`-style placeholders where people
were mentioned, and a `post` (rich text) message is paragraphs of tagged
elements — text with styles, links, mentions, images, code blocks. Both are
read back into the Markdown a person would have typed, with the bot's own
mention taken out.

Going out, an agent's Markdown is sent as a `post` whose one element is an
`md` block, which Lark renders as CommonMark with GitHub's extensions. The
body needs no conversion, only two things a person never typed: real mentions
for the people Switch knows, and nothing a body can use to mention anybody
else.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from switch_core.bridges.collaboration.chunking import split_markdown

# Lark refuses a post or a card whose request body is over 30 KB. Measured
# here in characters, and kept well under so text in a script with multi-byte
# characters, and the escaping JSON adds, still fits.
MAX_POST_CHARS = 7000

# The locale a post is written under. A post in one locale is shown to every
# reader whatever their client's language.
_LOCALE = "en_us"

_ZERO_WIDTH_SPACE = "​"


@dataclass(frozen=True)
class FileRef:
    """A file a message carries, to download through the message."""

    kind: Literal["image", "file"]
    key: str
    name: str | None = None


@dataclass
class Inbound:
    """A received message as Switch reads it."""

    text: str
    mentions_bot: bool = False
    mentioned: list[str] = field(default_factory=list)
    files: list[FileRef] = field(default_factory=list)


def _object(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


class _Mentions:
    """Who each placeholder in a message stands for, and how to write them.

    `handles` names the people Switch has a handle for, by open id; anyone
    else is written by the name Lark shows, with its spaces taken out so it
    still reads as one `@word`.
    """

    def __init__(
        self, mentions: object, bot_open_id: str | None, handles: Mapping[str, str]
    ) -> None:
        self._by_key: dict[str, tuple[str, str]] = {}
        for mention in mentions if isinstance(mentions, list) else []:
            if not isinstance(mention, dict):
                continue
            key = mention.get("key")
            # An event names the person by an object of ids; a message read
            # through the API, by the open id alone.
            ids = mention.get("id")
            open_id = ids.get("open_id") if isinstance(ids, dict) else ids
            if isinstance(key, str) and key:
                self._by_key[key] = (
                    str(open_id or ""),
                    str(mention.get("name") or ""),
                )
        self._bot = bot_open_id
        self._handles = handles
        self.mentions_bot = False
        self.mentioned: list[str] = []

    def write(self, key_or_id: str, name: str | None = None) -> str:
        """`@handle` for a placeholder or an open id; empty for the bot."""
        if key_or_id in ("@_all", "all"):
            return "@all"
        open_id, shown = self._by_key.get(key_or_id, (key_or_id, name or ""))
        if open_id and open_id == self._bot:
            self.mentions_bot = True
            return ""
        if open_id:
            self.mentioned.append(open_id)
        handle = self._handles.get(open_id) if open_id else None
        if handle:
            return f"@{handle}"
        word = re.sub(r"\s+", "", shown or name or "")
        return f"@{word}" if word else ""

    def in_text(self, text: str) -> str:
        """`text` with each `@_user_N` and `@_all` placeholder written out."""
        if not self._by_key and "@_all" not in text:
            return text
        return re.sub(r"@_(?:user_\d+|all)", lambda m: self.write(m.group(0)), text)


_AT_TAG = re.compile(
    r"<at\s+(?:user_)?id\s*=\s*\"?([^\"\s>]+)\"?[^>]*>(.*?)</at>", re.IGNORECASE
)


def _styled(text: str, style: object) -> str:
    if not text.strip() or not isinstance(style, list):
        return text
    if "lineThrough" in style:
        text = f"~~{text}~~"
    if "italic" in style:
        text = f"_{text}_"
    if "bold" in style:
        text = f"**{text}**"
    return text


def _post_element(
    element: dict[str, Any], mentions: _Mentions, files: list[FileRef]
) -> str:
    tag = element.get("tag")
    if tag == "text":
        return _styled(str(element.get("text") or ""), element.get("style"))
    if tag == "a":
        label = str(element.get("text") or "")
        href = str(element.get("href") or "")
        if not href or label == href:
            return label or href
        return f"[{label}]({href})"
    if tag == "at":
        return mentions.write(
            str(element.get("user_id") or ""), str(element.get("user_name") or "")
        )
    if tag == "md":
        body = str(element.get("text") or "")
        return _AT_TAG.sub(lambda m: mentions.write(m.group(1), m.group(2)), body)
    if tag == "code_block":
        language = str(element.get("language") or "").lower()
        return f"```{language}\n{element.get('text') or ''}\n```"
    if tag == "hr":
        return "---"
    if tag == "emotion":
        return f":{element.get('emoji_type') or ''}:"
    if tag == "img" and element.get("image_key"):
        files.append(FileRef("image", str(element["image_key"])))
    elif tag == "media" and element.get("file_key"):
        files.append(FileRef("file", str(element["file_key"])))
    return ""


def _read_post(body: dict[str, Any], mentions: _Mentions, files: list[FileRef]) -> str:
    # Received, a post is `{title, content}`; as written, it is the same
    # under a locale. `content_v2` keeps the Markdown an `md` block was
    # written in, where `content` has it flattened.
    if "content" not in body and "content_v2" not in body:
        for value in body.values():
            if isinstance(value, dict) and "content" in value:
                body = value
                break
    paragraphs = body.get("content_v2") or body.get("content")
    lines: list[str] = []
    title = str(body.get("title") or "").strip()
    if title:
        lines.append(f"**{title}**")
    for paragraph in paragraphs if isinstance(paragraphs, list) else []:
        if not isinstance(paragraph, list):
            continue
        line = "".join(
            _post_element(element, mentions, files)
            for element in paragraph
            if isinstance(element, dict)
        )
        # A paragraph that opened with the bot's mention, now taken out.
        lines.append(line.lstrip(" "))
    return "\n".join(lines)


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def read_message(
    message_type: str,
    content: object,
    mentions: object,
    bot_open_id: str | None,
    handles: Mapping[str, str],
) -> Inbound:
    """What a Lark message says, and the files it carries.

    The bot's mention is how a person in a group reaches the bot at all, so
    it is the address on the envelope rather than part of the message: left
    in, every message would open with the bot's name.
    """
    body = _object(content)
    reader = _Mentions(mentions, bot_open_id, handles)
    files: list[FileRef] = []
    if message_type == "text":
        text = reader.in_text(str(body.get("text") or ""))
    elif message_type == "post":
        text = _read_post(body, reader, files)
    elif message_type == "image":
        text = ""
        if body.get("image_key"):
            files.append(FileRef("image", str(body["image_key"])))
    elif message_type in ("file", "audio", "media"):
        text = ""
        if body.get("file_key"):
            files.append(
                FileRef(
                    "file",
                    str(body["file_key"]),
                    str(body.get("file_name") or "") or None,
                )
            )
    else:
        text = ""
    return Inbound(
        text=_tidy(text),
        mentions_bot=reader.mentions_bot,
        mentioned=reader.mentioned,
        files=files,
    )


# A Lark mention in raw markup: `<at user_id="…">` in a post's Markdown and
# `<at id=…>` in a card's.
_RAW_MENTION = re.compile(r"<(?=\s*at[\s>])", re.IGNORECASE)


def defuse_raw_mentions(text: str) -> str:
    """Break any Lark mention markup a body carries.

    A body is somebody else's words — an agent's reply, a relayed message —
    and `<at user_id="all"></at>` in it would page everyone in the group.
    Only the mentions this bridge writes itself, for people Switch knows, may
    do that. A zero-width space keeps the text legible and the markup inert.
    """
    return _RAW_MENTION.sub(f"<{_ZERO_WIDTH_SPACE}", text)


def post_mention(open_id: str, name: str | None = None) -> str:
    """A mention in a post's Markdown, which notifies the person named."""
    label = (name or "").replace("<", "").replace(">", "")
    return f'<at user_id="{open_id}">{label}</at>'


def card_mention(open_id: str) -> str:
    """A mention in a card's Markdown, which notifies the person named."""
    return f"<at id={open_id}></at>"


#: Pages everyone in a group, in a post.
ROOM_WIDE_MENTION = '<at user_id="all"></at>'


def render_mentions(
    text: str, targets: Mapping[str, str], *, card: bool = False
) -> str:
    """`@name` for each person Switch knows, written as a real Lark mention.

    Without this an agent writing `@ada` reaches nobody: Lark notifies only
    for its own markup, never for the plain word. Longest names first, so
    `@ada.l` is not taken for `@ada` followed by `.l`.
    """
    if not targets or "@" not in text:
        return text
    names = sorted(targets, key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w@<​])@("
        + "|".join(re.escape(name) for name in names)
        + r")(?![\w.-]*\w)",
        re.IGNORECASE,
    )
    folded = {name.casefold(): target for name, target in targets.items()}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        target = folded.get(name.casefold())
        if not target:
            return match.group(0)
        return card_mention(target) if card else post_mention(target, name)

    return pattern.sub(replace, text)


def post_content(markdown: str) -> dict[str, Any]:
    """A `post` message's content: one Markdown block."""
    return {_LOCALE: {"title": "", "content": [[{"tag": "md", "text": markdown}]]}}


_POST_MENTION = re.compile(r'<at user_id="([^"]+)">[^<]*</at>')


def for_card(markdown: str) -> str:
    """Rendered post Markdown as a card's Markdown, which writes a mention
    its own way. Only the mentions this bridge wrote match: a defused one has
    a zero-width space after its `<`."""
    return _POST_MENTION.sub(lambda m: card_mention(m.group(1)), markdown)


def chunk(text: str, limit: int = MAX_POST_CHARS) -> list[str]:
    """`text` as posts Lark will take, split where a reader would split."""
    return [part for part in split_markdown(text, limit) if part.strip()] or [text]
