from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any

# Google Chat text limit is 32,000 bytes. We use 30,000 to leave headroom for formatting/overhead.
MAX_CHAT_MESSAGE_BYTES = 30000
# A code block reopened in the next chunk carries its language tag only up to
# this long, so the room a reopening takes is bounded.
_MAX_REOPENED_LANGUAGE = 32

# How many threads' first messages, and messages' threads, are remembered.
THREADS_REMEMBERED = 5000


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


def message_chunks(text: str) -> list[str]:
    """`text` as the messages Google Chat takes it in: its line breaks kept
    (`keep_line_breaks`), then split (`split_message_chunks`).

    In that order, because keeping a break adds two bytes to the line. Added
    after the split, a part with many short lines went out larger than it was
    measured and past Google's 32,000 bytes, which Google refuses whole. The
    parts are sent as they are (`create_message(line_breaks_kept=True)`).
    """
    return split_message_chunks(keep_line_breaks(text))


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


_FENCE = re.compile(r"^\s*(```|~~~)")


def keep_line_breaks(text: str) -> str:
    """`text` with each line break inside running text made a hard break.

    Google Chat's Markdown joins lines separated by one newline into a single
    paragraph, so an address, a log excerpt or a notice written one item per
    line would run together. Two spaces before the newline keep the break.
    Code blocks keep their lines as they are, and a table's rows are left
    alone so it still reads as a table.
    """
    lines = text.split("\n")
    out: list[str] = []
    in_code = False
    for index, line in enumerate(lines):
        fence = bool(_FENCE.match(line))
        if fence:
            in_code = not in_code
        following = lines[index + 1] if index + 1 < len(lines) else ""
        joins_next = (
            not in_code
            and not fence
            and line.strip() != ""
            and following.strip() != ""
            and not line.lstrip().startswith("|")
            and not following.lstrip().startswith("|")
            and not _FENCE.match(following)
            and not line.endswith("  ")
            and not line.endswith("\\")
        )
        out.append(line + "  " if joins_next else line)
    return "\n".join(out)
