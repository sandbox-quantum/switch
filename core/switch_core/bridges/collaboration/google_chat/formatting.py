from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any

# Google Chat text limit is 32,000 bytes. We use 30,000 to leave headroom for formatting/overhead.
MAX_CHAT_MESSAGE_BYTES = 30000
# A code block reopened in the next chunk carries its language tag only up to
# this long, so the room a reopening takes is bounded.
_MAX_REOPENED_LANGUAGE = 32

# Fenced code blocks, and inline code spans: neither is converted.
_FENCED_CODE = re.compile(r"(```[\s\S]*?```)")
_INLINE_CODE = re.compile(r"(`[^`\n]+`)")
# Pattern for Markdown links: [text](url)
_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
# Pattern for bold: **text** or __text__
_BOLD_PATTERN = re.compile(r"(?<!\*)\*\*([^*\n]+?)\*\*(?!\*)|(?<!_)__([^_\n]+?)__(?!_)")
# Bold and italic at once: ***text***
_BOLD_ITALIC_PATTERN = re.compile(r"(?<!\*)\*\*\*([^*\n]+?)\*\*\*(?!\*)")
# Pattern for strikethrough: ~~text~~
_STRIKE_PATTERN = re.compile(r"~~([^~\n]+?)~~")
# Markdown italic written with one asterisk on each side, hugging the words:
# `*text*`. A bullet's `* ` and the asterisks of `2 * 3` have a space inside
# and are left alone; `**bold**` is not matched at either of its asterisks.
_ASTERISK_ITALIC_PATTERN = re.compile(
    r"(?<![*\w])\*(?=[^\s*])([^*\n]*?)(?<=[^\s*])\*(?![*\w])"
)
# A heading line: one to six hashes, a space, the words, and optional closing
# hashes.
_HEADING_PATTERN = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
# The rule under a table's header row: `|---|:--:|`.
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
# The most a table may hold and still be drawn with its columns lined up.
# Lining up pads every row to the widest, so the drawing can be far larger
# than the table as written; past any of these it is drawn row by row instead.
MAX_ALIGNED_TABLE_COLUMNS = 20
MAX_ALIGNED_TABLE_ROWS = 200
MAX_ALIGNED_TABLE_CELL = 80
MAX_ALIGNED_TABLE_CHARS = 12000
# How many threads' first messages, and messages' threads, are remembered.
THREADS_REMEMBERED = 5000


def markdown_to_google_chat(text: str) -> str:
    """Markdown as Google Chat's own text formatting.

    Chat reads `*bold*`, `_italic_`, `~strike~`, `` `code` ``, fenced code and
    `<url|text>` links, and draws a line starting `* ` or `- ` as a bullet. It
    has no headings and no tables, so a heading becomes a bold line and a
    table a monospace block with its columns lined up. Code is left exactly
    as written.
    """
    if not text:
        return ""

    parts: list[str] = []
    for index, piece in enumerate(_FENCED_CODE.split(text)):
        if index % 2:
            parts.append(piece)
        else:
            parts.append(_convert_outside_fences(piece))
    return "".join(parts)


def _convert_outside_fences(text: str) -> str:
    """Convert text that holds no fenced code: its tables, then the rest."""
    lines = text.split("\n")
    out: list[str] = []
    prose: list[str] = []

    def flush_prose() -> None:
        if prose:
            out.append(_convert_lines("\n".join(prose)))
            prose.clear()

    at = 0
    while at < len(lines):
        if (
            "|" in lines[at]
            and at + 1 < len(lines)
            and "|" in lines[at + 1]
            and _TABLE_RULE.match(lines[at + 1])
        ):
            end = at + 2
            while end < len(lines) and "|" in lines[end] and lines[end].strip():
                end += 1
            flush_prose()
            out.append(_table_as_monospace([lines[at], *lines[at + 2 : end]]))
            at = end
        else:
            prose.append(lines[at])
            at += 1
    flush_prose()
    return "\n".join(out)


def _table_cells(row: str) -> list[str]:
    """One table row's cells as plain words: a monospace block draws no
    formatting, so the marks are dropped and a link keeps its address."""
    inner = row.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    cells = []
    for cell in re.split(r"(?<!\\)\|", inner):
        cell = _LINK_PATTERN.sub(r"\1 (\2)", cell.replace("\\|", "|"))
        cell = re.sub(r"\*\*|__|~~|`", "", cell)
        cells.append(cell.strip())
    return cells


def _table_as_monospace(rows: list[str]) -> str:
    """A Markdown table, header row first, as a fenced block whose columns
    line up in a monospace font.

    A table too wide, too long or too uneven to line up within
    `MAX_ALIGNED_TABLE_CHARS` keeps its rows as written, cell after cell, so
    what is sent is never much larger than what was written.
    """
    table = [_table_cells(row) for row in rows]
    columns = max(len(cells) for cells in table)
    widths = [0] * min(columns, MAX_ALIGNED_TABLE_COLUMNS)
    for cells in table:
        for col, cell in enumerate(cells[: len(widths)]):
            widths[col] = max(widths[col], len(cell))
    drawn_row = sum(widths) + 3 * (columns - 1) + 1
    if (
        columns > MAX_ALIGNED_TABLE_COLUMNS
        or len(table) > MAX_ALIGNED_TABLE_ROWS
        or max(widths, default=0) > MAX_ALIGNED_TABLE_CELL
        or drawn_row * (len(table) + 1) > MAX_ALIGNED_TABLE_CHARS
    ):
        return "\n".join(["```", *(" | ".join(cells) for cells in table), "```"])

    def draw(cells: list[str]) -> str:
        padded = cells + [""] * (columns - len(cells))
        return " | ".join(
            cell.ljust(width) for cell, width in zip(padded, widths, strict=True)
        ).rstrip()

    rule = "-+-".join("-" * width for width in widths)
    return "\n".join(["```", draw(table[0]), rule, *map(draw, table[1:]), "```"])


def _convert_lines(text: str) -> str:
    """Convert prose that holds no fenced code and no table, leaving its
    inline code spans as written."""
    lines: list[str] = []
    for line in text.split("\n"):
        heading = _HEADING_PATTERN.match(line)
        words = heading.group(1) if heading else line
        converted = "".join(
            piece if index % 2 else _convert_prose(piece)
            for index, piece in enumerate(_INLINE_CODE.split(words))
        )
        if heading and converted:
            # Bold cannot sit inside bold, so the heading's own is dropped.
            converted = f"*{converted.replace('*', '')}*"
        lines.append(converted)
    return "\n".join(lines)


def _convert_prose(prose: str) -> str:
    """Convert Markdown's inline marks in text that holds no code."""
    res = _LINK_PATTERN.sub(r"<\2|\1>", prose)
    # Italics first: once `**bold**` is Chat's `*bold*`, nothing tells it from
    # Markdown's `*italic*`.
    res = _BOLD_ITALIC_PATTERN.sub(r"**_\1_**", res)
    res = _ASTERISK_ITALIC_PATTERN.sub(r"_\1_", res)
    res = _BOLD_PATTERN.sub(lambda m: f"*{m.group(1) or m.group(2)}*", res)
    return _STRIKE_PATTERN.sub(r"~\1~", res)


def split_message_chunks(
    text: str, max_bytes: int = MAX_CHAT_MESSAGE_BYTES
) -> list[str]:
    """Split a long text message into chunks below `max_bytes` without breaking code fences."""
    if not text:
        return [""]

    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) <= max_bytes:
        return [text]

    chunks: list[str] = []
    remaining = text
    in_code_block = False
    code_block_lang = ""

    while remaining:
        prefix = ""
        if in_code_block:
            # A language tag so long it would crowd the code out of every
            # part is dropped from the reopened fences.
            lang = (
                code_block_lang
                if len(code_block_lang) <= _MAX_REOPENED_LANGUAGE
                else ""
            )
            prefix = f"```{lang}\n"

        # If remaining fits in one chunk taking prefix into account
        if len((prefix + remaining).encode("utf-8")) <= max_bytes:
            chunks.append(prefix + remaining)
            break

        # Available space for candidate: max_bytes - len(prefix) - 10 (for trailing \n```)
        budget = max_bytes - len(prefix.encode("utf-8")) - 10
        # The longest prefix within `budget` bytes, never cutting a character
        # in two, and at least one character so every pass makes progress.
        candidate_len = max(
            1,
            len(
                remaining[: max(budget, 0)]
                .encode("utf-8")[: max(budget, 0)]
                .decode("utf-8", errors="ignore")
            ),
        )

        segment = remaining[:candidate_len]

        # Look for natural split boundaries: \n\n, then \n, then space
        split_pos = -1
        p_idx = segment.rfind("\n\n")
        if p_idx > candidate_len // 2:
            split_pos = p_idx + 2
        else:
            n_idx = segment.rfind("\n")
            if n_idx > candidate_len // 2:
                split_pos = n_idx + 1
            else:
                s_idx = segment.rfind(" ")
                if s_idx > candidate_len // 2:
                    split_pos = s_idx + 1
                else:
                    split_pos = candidate_len

        chunk_text = remaining[:split_pos]
        remaining = remaining[split_pos:].lstrip("\r\n")

        # Check code fence balance in chunk_text
        fence_matches = list(re.finditer(r"```([a-zA-Z0-9_-]*)", chunk_text))
        for fm in fence_matches:
            if not in_code_block:
                in_code_block = True
                code_block_lang = fm.group(1).strip()
            else:
                in_code_block = False
                code_block_lang = ""

        out_chunk = prefix + chunk_text
        if in_code_block:
            # Need to close open fence for this chunk
            out_chunk = out_chunk + "\n```"

        chunks.append(out_chunk)

    return chunks


def is_app_user(user: dict[str, Any]) -> bool:
    """Whether a Chat API user is an app rather than a person."""
    return user.get("type") == "BOT" or user.get("name") == "users/app"


def bot_mention_annotations(
    annotations: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """The USER_MENTION annotations that point at an app."""
    return [
        ann
        for ann in annotations or []
        if ann.get("type") == "USER_MENTION"
        and is_app_user(ann.get("userMention", {}).get("user", {}))
    ]


def strip_bot_mention(
    text: str,
    argument_text: str | None,
    annotations: list[dict[str, Any]] | None,
) -> str:
    """The message body without the app's own @mention.

    Google computes `argumentText` for messages addressed to the app, so it is
    used when present. Otherwise only the spans the annotations identify as an
    app mention are cut; any other `@name` in the text is left for routing.
    """
    if argument_text is not None and argument_text.strip():
        return argument_text.strip()
    if not text:
        return ""

    spans: list[tuple[int, int]] = []
    for ann in bot_mention_annotations(annotations):
        start = ann.get("startIndex")
        length = ann.get("length")
        if isinstance(start, int) and isinstance(length, int):
            spans.append((start, start + length))
            continue
        name = ann.get("userMention", {}).get("user", {}).get("displayName")
        if name:
            found = re.search(rf"@{re.escape(name)}(?![\w-])", text)
            if found:
                spans.append(found.span())

    result = text
    for start, end in sorted(set(spans), reverse=True):
        head, tail = result[:start], result[end:]
        if head.endswith(" ") and tail.startswith(" "):
            tail = tail[1:]
        result = head + tail
    return result.strip()


def slash_command_annotation(
    annotations: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """The annotation marking the slash command a message ran, if it ran one."""
    for ann in annotations or []:
        if ann.get("type") == "SLASH_COMMAND":
            return ann
    return None


def slash_command_args(
    text: str,
    argument_text: str | None,
    annotations: list[dict[str, Any]] | None,
) -> str:
    """What was typed after a slash command.

    The annotation says where the command sits in the text, so it is cut out
    when it gives a span. Otherwise `argumentText` is the body without it. A
    command name still at the head of either is dropped, so the command never
    receives its own name as an argument.
    """
    ann = slash_command_annotation(annotations)
    typed = str((ann or {}).get("slashCommand", {}).get("commandName") or "")
    start = (ann or {}).get("startIndex")
    length = (ann or {}).get("length")
    if isinstance(start, int) and isinstance(length, int):
        args = (text[:start] + text[start + length :]).strip()
    else:
        args = (argument_text if argument_text is not None else text).strip()
    if typed and (args == typed or args.startswith(typed + " ")):
        args = args[len(typed) :].strip()
    return args


# A message's resource name is `spaces/S/messages/THREAD.MESSAGE`, and the
# message that started thread `spaces/S/threads/THREAD` is
# `spaces/S/messages/THREAD.THREAD`. Google writes names this way but does not
# promise to; the two functions below are the only places that rely on it,
# each answers None for a name of any other shape, and `ThreadsSeen` asks them
# only about a message or thread it has not seen for itself.
_THREAD_NAME = re.compile(r"^(spaces/[^/]+)/threads/([^/.]+)$")
_MESSAGE_NAME = re.compile(r"^(spaces/[^/]+)/messages/([^/.]+)\.[^/.]+$")


def thread_root_message(thread_name: str | None) -> str | None:
    """The name of the message that started `thread_name`."""
    found = _THREAD_NAME.match(thread_name or "")
    if found is None:
        return None
    space, thread = found.groups()
    return f"{space}/messages/{thread}.{thread}"


def thread_of_message(message_name: str | None) -> str | None:
    """The name of the thread `message_name` sits in."""
    found = _MESSAGE_NAME.match(message_name or "")
    if found is None:
        return None
    space, thread = found.groups()
    return f"{space}/threads/{thread}"


def space_of_message(message_name: str | None) -> str | None:
    """The space a message sits in, read off its resource name."""
    parts = (message_name or "").split("/")
    if len(parts) == 4 and parts[0] == "spaces" and parts[2] == "messages":
        return f"spaces/{parts[1]}"
    return None


class ThreadsSeen:
    """Which thread each message sits in, and which message started each
    thread, as the messages themselves said.

    Google does not promise the shape of its names, so what a message payload
    says is believed first and the naming convention above only fills in for
    a message or thread never seen. Kept in memory and bounded: after a
    restart, or for an old thread, the convention answers.
    """

    def __init__(self) -> None:
        self._thread_of: OrderedDict[str, str] = OrderedDict()
        self._root_of: OrderedDict[str, str] = OrderedDict()

    @staticmethod
    def _keep(memory: OrderedDict[str, str], key: str, value: str) -> None:
        memory[key] = value
        memory.move_to_end(key)
        while len(memory) > THREADS_REMEMBERED:
            memory.popitem(last=False)

    def note(
        self, message: dict[str, Any], *, started_thread: bool | None = None
    ) -> None:
        """Learn from a message payload, inbound or the answer to a post.

        `started_thread` says whether the message is the first of its thread
        where the caller knows, as it does for a post it made with no thread
        to reply in. Otherwise `threadReply` says, where the payload carries
        the message's words: a payload that only names a message says nothing
        about where it sits. The first message seen to start a thread stays
        its root.
        """
        name = message.get("name")
        thread = (message.get("thread") or {}).get("name")
        if not name or not thread:
            return
        self._keep(self._thread_of, str(name), str(thread))
        if started_thread is None:
            started_thread = "sender" in message and not message.get("threadReply")
        if started_thread and str(thread) not in self._root_of:
            self._keep(self._root_of, str(thread), str(name))

    def thread_of(self, message_name: str | None) -> str | None:
        """The thread `message_name` sits in, or None when nothing says."""
        if not message_name:
            return None
        return self._thread_of.get(message_name) or thread_of_message(message_name)

    def root_of(self, thread_name: str | None) -> str | None:
        """The message that started `thread_name`, or None when nothing says."""
        if not thread_name:
            return None
        return self._root_of.get(thread_name) or thread_root_message(thread_name)

    def reply_root(self, message: dict[str, Any]) -> str | None:
        """The message a thread reply answers under, or None for a top-level
        message.

        Every Chat message names a thread, its own when it starts one, so
        `threadReply` is what tells a reply from a top-level message.
        """
        if not message.get("threadReply"):
            return None
        return self.root_of((message.get("thread") or {}).get("name"))
