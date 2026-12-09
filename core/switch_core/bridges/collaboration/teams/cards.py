from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from switch_core.agent_display_name import defuse_label_markup
from switch_core.bridges.collaboration.adapter import AgentRendering
from switch_core.bridges.collaboration.chunking import FencedCode, split_fenced_code
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    INTERRUPT_LABEL,
    Control,
    position_action,
)
from switch_core.bridges.collaboration.teams.connector import ACTIVITY_SIZE_LIMIT
from switch_core.invite_offers import INVITE_ACTION, InviteOffer
from switch_core.ui_spec import (
    UI_ACTION_PREFIX,
    UI_POSITION_PREFIX,
    ActionsProps,
    ButtonProps,
    CardProps,
    ChartProps,
    DividerProps,
    FieldProps,
    FieldsProps,
    ImageProps,
    LinkButtonProps,
    PieChart,
    TableProps,
    TextProps,
    UISpec,
    button_action,
    card_buttons,
)

logger = logging.getLogger(__name__)

ADAPTIVE_CARD_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"

# What a press on a Switch control calls itself. Teams hands the verb back
# untouched, so it is the first thing a press is checked against: an action
# from some other app's card is not one this bridge has any business reading.
ANSWER_VERB = "switch/answerRequest"

# And what a press on a status card's stop control calls itself. Its own verb
# rather than a field inside the answer's, because the verb is what a press is
# recognised by: two controls that arrive under one name have to be told apart
# by the shape of what they carry, and that is a reading this would rather not
# have to get right.
INTERRUPT_VERB = "switch/interruptTurn"

# And what a press on a button of an agent's card (`ui_spec`) calls itself.
CARD_BUTTON_VERB = "switch/cardButton"

# And what a press on an Invite button under one of Switch's own notices
# (`invite_offers`) calls itself.
INVITE_VERB = "switch/inviteAgent"

# Where the press carries what it is answering. Nested under one key because
# Teams merges a card's input values into the same object, and a flat name is a
# collision waiting for the first card here to grow an input.
_ANSWER_DATA = "switchAnswer"

# And where a stop press carries the turn it ends. Nested for the same reason,
# under a key of its own so neither control can read the other's data even if
# a client sent the wrong verb with it.
_INTERRUPT_DATA = "switchInterrupt"

# And where a card button carries its action id and value, nested likewise.
_CARD_BUTTON_DATA = "switchCard"

# And where an Invite button carries the agent it invites, nested likewise.
_INVITE_DATA = "switchInvite"

# The schema version a card declares once it has something to press.
# Action.Execute — the only card action that reaches a bot with a reply the
# presser alone sees — arrived in 1.4, so this is a version above what the
# action itself requires; lowering it would widen the set of clients that can
# render the card, which is a question for a real client rather than for the
# schema. A card with nothing to press stays at 1.4: a client too old for the
# declared version falls back to `fallbackText` for the whole card, which is a
# cost worth paying only where there is something to gain.
_ACTION_VERSION = "1.5"
_BASE_VERSION = "1.4"

# The elements a fold is made of. Named rather than generated because the
# buttons and the container have to refer to each other by id, and all three
# live in one card at a time: a Switch card carries at most one turn.
_DETAIL_ID = "switchActivityDetail"
_SHOW_ID = "switchActivityShow"
_HIDE_ID = "switchActivityHide"
_SHOW_TITLE = "Show activity"
_HIDE_TITLE = "Hide activity"

# How much of an option's label a button shows. Not a documented Teams limit —
# it is where a row of buttons stops being readable. Safe to impose because the
# body above lists every option in full, so the button only has to say which.
_MAX_ACTION_TITLE = 60

# A line markdown would set as a list item: a bullet or a number, indented by
# less than the four spaces that would make it a code block instead.
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d+[.)]) ")

# A TextBlock costs roughly this much JSON around whatever line it carries,
# measured the way Teams measures an activity — its keys are ASCII, so UTF-16
# counts each of them twice.
_BLOCK_OVERHEAD = 140

# What all that structure may add up to. The connector refuses an activity over
# 64 KiB on the same metric, and a body split a line to a block spends the
# budget on punctuation: a thousand characters written as five hundred short
# lines cost seventy kilobytes of braces to say. Past this the body is set as
# one block again, so a long message is judged on its own length rather than on
# the shape it was drawn in.
_BLOCK_BUDGET = 8 * 1024

# The languages a Teams `CodeBlock` highlights, by the names a fence's info
# string gives them. Any other name, or none, is drawn as plain text.
_CODE_LANGUAGES = {
    **dict.fromkeys(
        ("bash", "sh", "shell", "zsh", "ksh", "console", "shellsession"), "Bash"
    ),
    **dict.fromkeys(("c", "h"), "C"),
    **dict.fromkeys(("cpp", "c++", "cc", "cxx", "hpp", "hxx"), "C++"),
    **dict.fromkeys(("cs", "csharp", "c#"), "C#"),
    "css": "CSS",
    **dict.fromkeys(("bat", "batch", "cmd", "dos"), "DOS"),
    **dict.fromkeys(("go", "golang"), "Go"),
    **dict.fromkeys(("graphql", "gql"), "GraphQL"),
    **dict.fromkeys(("html", "htm", "xhtml"), "HTML"),
    "java": "Java",
    **dict.fromkeys(("javascript", "js", "jsx", "mjs", "cjs", "node"), "JavaScript"),
    **dict.fromkeys(("json", "jsonc"), "JSON"),
    **dict.fromkeys(("perl", "pl"), "Perl"),
    "php": "PHP",
    **dict.fromkeys(("powershell", "pwsh", "ps1", "ps"), "PowerShell"),
    **dict.fromkeys(("python", "py", "python3", "py3"), "Python"),
    **dict.fromkeys(
        ("sql", "postgresql", "postgres", "psql", "mysql", "sqlite", "tsql", "plsql"),
        "SQL",
    ),
    **dict.fromkeys(("typescript", "ts", "tsx"), "TypeScript"),
    **dict.fromkeys(("vb", "vbnet", "vb.net", "visualbasic"), "Visual Basic"),
    **dict.fromkeys(("verilog", "systemverilog", "sv"), "Verilog"),
    "vhdl": "VHDL",
    **dict.fromkeys(("xml", "xsd", "xsl", "xslt", "svg"), "XML"),
}

# What a card spends outside its body — the agent's header, mention entities,
# the activity around it — allowed for when working out what is left.
_CARD_SHELL = 2 * 1024

# What the tables and code of one Teams message may add beyond their own text:
# a table spends about 180 bytes of structure on every cell, and a code block
# carries its code a second time for mobile, which draws no `CodeBlock`. Half
# the activity's size limit, which leaves the other half for a message's text
# (`_PART_CHARS` in the adapter), its two previews and its prose blocks with
# room to spare. A table with more rows than one message can afford goes out
# over several (`cut_long_tables`).
_DRAWN_PART_BUDGET = ACTIVITY_SIZE_LIMIT // 2

# How much of a message Teams is given beside its card, as the notification
# preview (`summary`) and as what a surface that cannot draw the card shows
# (`fallbackText`). Both count toward the activity's size limit.
PREVIEW_MAX = 1000

# How long a card button's value may be and still travel in the press. A
# longer one is named by its position on the card instead, which core
# resolves against the room's copy of the card just the same
# (`pressed_button`), so the value is not paid for in the card's size.
_VALUE_IN_PRESS_MAX = 100

# What a card is fitted to: the connector's limit, less what wraps the
# activity when it opens a thread of its own.
_FIT_LIMIT = ACTIVITY_SIZE_LIMIT - 1024

# The shortest a long text is cut to while fitting a card, before parts of
# the card are left off instead.
_SHORTEST_CUT = 80

# Where a table row's cells divide: a pipe not escaped by a backslash.
_CELL_DIVIDER = re.compile(r"(?<!\\)\|")
# One cell of the row under a table's header: hyphens, with a colon at either
# end saying how the column aligns.
_DELIMITER_CELL = re.compile(r":?-+:?")
# A single-backtick code span on one line, as `clients.mentions` reads one.
_CODE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")


def _as_written(text: str) -> str:
    return text


def _code_spans_as_text(text: str) -> str:
    """`text` with each inline code span as its content, without the
    backticks: a TextBlock has no inline code, and shows them as written.

    A span is how Switch writes a value it does not vouch for, where no
    platform resolves a mention or a link, so its content is defused
    (`defuse_label_markup`): an `@name` or `<at>` in it stays text, and a
    `[text](url)` in it is not made a link. A span with none of those is its
    plain content."""
    return _CODE_SPAN.sub(lambda span: defuse_label_markup(span.group(1)), text)


def preview(text: str) -> str:
    """`text` as a card's notification preview or `fallbackText`: whole up to
    `PREVIEW_MAX` characters, cut short with "…" past that.

    Teams carries both beside the card on every activity and counts them
    toward its size limit, so a message only the card has room for is not
    repeated whole twice more."""
    return _shortened(text, PREVIEW_MAX)


def _shortened(text: str, longest: int) -> str:
    return text if len(text) <= longest else text[: longest - 1].rstrip() + "…"


def body_blocks(body: str, text: Callable[[str], str]) -> list[dict[str, Any]]:
    """A message body as card elements: prose a line to a TextBlock, fenced
    code as a `CodeBlock`, and a Markdown table as a `Table`.

    `text` renders the prose — table cells included — for a TextBlock, which
    Teams reads as markdown. Code goes as written, since no element it is
    drawn in reads markup.

    One TextBlock renders markdown, where a lone newline is whitespace: a
    heading and the line under it arrive as one run-on sentence. Doubling the
    newline gives the break back but pays a full paragraph gap for it, so a
    six-line card is read as six paragraphs. Separate blocks give the break
    back and let `spacing` say what kind of break it is — `None` for a line
    that simply follows the one above, `Small` where the body itself left a
    blank line.

    Consecutive list items stay in one block, so they render as one list with
    its numbering intact rather than as several lists of one item each.
    Markdown already keeps those on their own lines.

    A TextBlock has no code and no tables, so a fence or a table set as lines
    arrives as its markup. A fence left open runs to the end of the body, as
    CommonMark reads it; a table inside a fence is code; and pipes without
    the row of hyphens under them are prose.

    A body with more lines than `_BLOCK_BUDGET` pays for has its prose set as
    one block between its code and tables instead, its breaks doubled. Every
    line survives, in order; what changes is that each gets a paragraph's gap
    rather than a line's. That is worth it against the alternative, which is
    the whole message refused for being made of too many short lines.

    Code and tables are drawn as their own elements while what they add
    beyond their text fits what is left of the activity's size limit: the
    card's shell, the body carried once, its previews in `summary` and
    `fallbackText` (`preview`), and its prose blocks. One that does not is set
    as monospace text instead, which every client draws, with a warning. A
    table is only that big here when it reached the card whole; a message
    posted in parts has its long tables cut first (`cut_long_tables`).
    """
    pieces: list[list[str] | _Drawn] = []
    for part in split_fenced_code(body):
        if isinstance(part, FencedCode):
            # An empty block draws nothing, but still parts the prose around it.
            pieces.append(_code_block(part) if part.code.strip() else [""])
        else:
            pieces.extend(_prose_pieces(text(part)))
    runs: list[tuple[str, list[str]]] = []
    # The first block sits against the card header, which is a gap of its own.
    gap = True
    groups: list[list[tuple[str, list[str]]] | _Drawn] = []
    for piece in pieces:
        if isinstance(piece, _Drawn):
            if runs:
                groups.append(runs)
                runs = []
            groups.append(piece)
            gap = True
            continue
        for line in piece:
            if not line.strip():
                gap = True
                continue
            if (
                not gap
                and runs
                and _LIST_ITEM.match(line)
                and _LIST_ITEM.match(runs[-1][1][-1])
            ):
                runs[-1][1].append(line)
                continue
            runs.append(("Small" if gap else "None", [line]))
            gap = False
    if runs:
        groups.append(runs)
    prose = [group for group in groups if isinstance(group, list)]
    lines = sum(map(len, prose))
    collapse = lines * _BLOCK_OVERHEAD > _BLOCK_BUDGET
    # Teams refuses the whole activity past its limit, and carries a preview
    # of the body beside the card twice, in `summary` and `fallbackText`.
    room = (
        ACTIVITY_SIZE_LIMIT
        - _CARD_SHELL
        - utf16_size(body)
        - 2 * utf16_size(preview(body))
        - (len(prose) if collapse else lines) * _BLOCK_OVERHEAD
    )
    out: list[dict[str, Any]] = []
    for group in groups:
        if isinstance(group, _Drawn):
            cost = utf16_size(group.element) - utf16_size(group.plain)
            if cost <= room:
                room -= cost
                out.append(group.element)
                continue
            logger.warning(
                "A %s in a Teams card is set as monospace text: the card has no "
                "room left to draw it as one",
                "table" if group.element["type"] == "Table" else "code block",
            )
            out.append({**_monospace(group.plain), "spacing": "Small"})
        elif collapse:
            out.append(
                {
                    "type": "TextBlock",
                    "text": "\n\n".join("\n".join(lines) for _, lines in group),
                    "wrap": True,
                    "spacing": group[0][0],
                }
            )
        else:
            out.extend(
                {
                    "type": "TextBlock",
                    "text": "\n".join(lines),
                    "wrap": True,
                    "spacing": spacing,
                }
                for spacing, lines in group
            )
    return out


@dataclass(frozen=True)
class _Drawn:
    """A code block or a table as its own element, and as the text it is set
    as instead where the card cannot afford the element."""

    element: dict[str, Any]
    plain: str


def utf16_size(value: object) -> int:
    """What `value` adds to an activity, by the metric the connector applies
    (`checked_payload`)."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-16-le"))


def _monospace(text: str) -> dict[str, Any]:
    """`text` exactly as written, in a fixed-width font: a TextRun reads no
    markdown, so nothing in it is taken for emphasis or a link."""
    return {
        "type": "RichTextBlock",
        "inlines": [{"type": "TextRun", "text": text, "fontType": "Monospace"}],
    }


def _code_block(fence: FencedCode) -> _Drawn:
    """A fenced block as a `CodeBlock`, highlighted where Teams knows the
    language. Teams draws a `CodeBlock` on desktop and the web only, so it
    falls back to the same code in a fixed-width font for mobile."""
    words = fence.info.split()
    return _Drawn(
        {
            "type": "CodeBlock",
            "codeSnippet": fence.code,
            "language": _CODE_LANGUAGES.get(words[0].casefold(), "PlainText")
            if words
            else "PlainText",
            "spacing": "Small",
            "fallback": _monospace(fence.code),
        },
        fence.code,
    )


def _prose_pieces(prose: str) -> list[list[str] | _Drawn]:
    """`prose` as runs of lines, with each Markdown table in it as a `Table`.

    A table is a header row, the row of hyphens under it with as many cells,
    and the rows beneath up to the first line that is blank or has no pipe.
    Rows are padded or cut to the header's width, as GitHub draws them.

    A `Table` gets no fallback: it is part of the schema version the card
    then declares, and a client too old for that draws `fallbackText` for the
    whole card instead."""
    lines = prose.split("\n")
    pieces: list[list[str] | _Drawn] = []
    run: list[str] = []
    at = 0
    while at < len(lines):
        end = _table_end(lines, at)
        if end is None:
            run.append(lines[at])
            at += 1
            continue
        headers = _cells(lines[at])
        align = _alignment(lines[at + 1])
        rows = [
            (cells + [""] * len(headers))[: len(headers)]
            for cells in map(_cells, lines[at + 2 : end])
        ]
        if run:
            pieces.append(run)
            run = []
        pieces.append(
            _Drawn(
                {**_table(headers, rows, align, _as_written), "spacing": "Small"},
                "\n".join(lines[at:end]),
            )
        )
        at = end
    if run:
        pieces.append(run)
    return pieces


def carry_table_headers(parts: list[str]) -> list[str]:
    """`parts` of one message, each part that carries on a table the part
    before it left open given that table's header and its row of hyphens
    again, so it is drawn as a table rather than as its rows' raw pipes.

    `split_markdown` cuts on lines and reopens a fence it cut through, but
    knows nothing of tables, and a table is only read as one under its header
    (`_alignment`). A table inside a fence is code, and is left alone."""
    carried: list[str] = []
    open_table: tuple[str, str] | None = None
    for part in parts:
        lines = part.split("\n")
        widths = _alignment(lines[0])
        if (
            widths is not None
            and carried
            and _ends_with_header_of(carried[-1], len(widths))
        ):
            # Cut between a table's header and its row of hyphens: the header
            # goes down to the part its rows are in.
            before, header = carried[-1].rsplit("\n", 1)
            carried[-1] = before
            part = f"{header}\n{part}"
        elif open_table is not None and "|" in lines[0] and widths is None:
            part = "\n".join([*open_table, part])
        carried.append(part)
        open_table = _table_open_at_end(part)
    return carried


def _ends_with_header_of(part: str, columns: int) -> bool:
    """Whether `part`'s last line could be the header of a table of
    `columns` columns whose row of hyphens begins the next part, and not
    the whole of `part` or code."""
    if "\n" not in part:
        return False
    segments = split_fenced_code(part)
    if not segments or isinstance(segments[-1], FencedCode):
        return False
    last = part.rsplit("\n", 1)[1]
    return "|" in last and _alignment(last) is None and len(_cells(last)) == columns


def _table_open_at_end(part: str) -> tuple[str, str] | None:
    """The header and hyphen row of the table `part` ends inside, if any."""
    segments = split_fenced_code(part)
    last = segments[-1] if segments else ""
    if isinstance(last, FencedCode):
        return None
    lines = last.split("\n")
    at = 0
    while at + 1 < len(lines):
        end = _table_end(lines, at)
        if end is None:
            at += 1
            continue
        if end == len(lines):
            return lines[at], lines[at + 1]
        at = end
    return None


def cut_long_tables(parts: list[str]) -> list[str]:
    """`parts` of one message, each table in them that is too big for one
    Teams message cut at its rows into several parts, each starting with the
    table's header and its row of hyphens, so every part draws it as a table
    (`body_blocks`) rather than as monospace text. A part with nothing to cut
    is left exactly as it was.

    A part's tables and code share `_DRAWN_PART_BUDGET`, at what a row of
    the table's width is measured to cost, so a part never asks its card for
    more than it has room to draw. A table inside a fence is code, and is
    left alone. Where one row is more than a part can afford, it goes alone
    under its header, and `body_blocks` sets it as monospace text."""
    return [piece for part in parts for piece in _cut_tables(part)]


def _cut_tables(part: str) -> list[str]:
    pieces: list[str] = []
    lines: list[str] = []
    left = _DRAWN_PART_BUDGET

    def flush() -> None:
        nonlocal lines, left
        pieces.append("\n".join(lines))
        lines = []
        left = _DRAWN_PART_BUDGET

    for segment in split_fenced_code(part):
        if isinstance(segment, FencedCode):
            cost = utf16_size(segment.code)
            if cost > left and any(line.strip() for line in lines):
                flush()
            lines.extend(segment.source.split("\n"))
            left -= cost
            continue
        prose = segment.split("\n")
        at = 0
        while at < len(prose):
            end = _table_end(prose, at)
            if end is None:
                lines.append(prose[at])
                at += 1
                continue
            header, under = prose[at], prose[at + 1]
            shell, row = _table_costs(len(_cells(header)))
            start = at + 2
            while True:
                fit = max(0, (left - shell) // row)
                if not fit and start < end and any(line.strip() for line in lines):
                    flush()
                    continue
                taken = min(end - start, max(fit, 1))
                lines.extend([header, under, *prose[start : start + taken]])
                left -= shell + taken * row
                start += taken
                if start == end:
                    break
                flush()
            at = end
    pieces.append("\n".join(lines))
    return pieces


def _table_costs(width: int) -> tuple[int, int]:
    """What a `Table` `width` columns wide costs with only its header row,
    and what each row under it adds: measured on a real one with empty
    cells, since the cells' text is counted with the rest of the body."""
    cells = [""] * width
    align = ["center"] * width
    header = utf16_size({**_table(cells, [], align, _as_written), "spacing": "Small"})
    with_row = utf16_size(
        {**_table(cells, [cells], align, _as_written), "spacing": "Small"}
    )
    return header, with_row - header


def has_code_or_table(body: str) -> bool:
    """Whether `body` has fenced code or a Markdown table in it: what a
    plain-text activity shows as its raw markup, and a card draws."""
    for segment in split_fenced_code(body):
        if isinstance(segment, FencedCode):
            return True
        lines = segment.split("\n")
        if any(_table_end(lines, at) is not None for at in range(len(lines))):
            return True
    return False


def _table_end(lines: list[str], at: int) -> int | None:
    """Where the table whose header is `lines[at]` ends — the index after
    its last row — or None when no table starts there.

    A table is a header row, the row of hyphens under it with as many cells,
    and the rows beneath up to the first line that is blank or has no pipe."""
    if at + 1 >= len(lines) or "|" not in lines[at]:
        return None
    align = _alignment(lines[at + 1])
    if align is None or len(align) != len(_cells(lines[at])):
        return None
    end = at + 2
    while end < len(lines) and lines[end].strip() and "|" in lines[end]:
        end += 1
    return end


def _cells(row: str) -> list[str]:
    """A table row's cells, without the pipes at either end of the row."""
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _CELL_DIVIDER.split(row)]


def _alignment(line: str) -> list[str] | None:
    """How each column aligns, if `line` is the row of hyphens under a
    table's header, and None if it is not one. It needs a pipe, so a line of
    hyphens under a heading stays the heading's underline."""
    if "|" not in line:
        return None
    cells = _cells(line)
    if not all(_DELIMITER_CELL.fullmatch(cell) for cell in cells):
        return None
    return [
        "center"
        if cell.startswith(":") and cell.endswith(":")
        else "right"
        if cell.endswith(":")
        else "left"
        for cell in cells
    ]


def answer_actions(token: str, controls: list[Control]) -> list[dict[str, Any]]:
    """A card's options as `Action.Execute` buttons, in the order they are drawn.

    What travels in the press is the card's opaque token and the number beside
    the option in the body — never the option's own id, its label, or anything
    about who may press it. The number is what a typed answer names too, so the
    two ways of answering mean the same thing by the same word, and both are
    resolved against the record rather than trusted.

    Wrapped in an `ActionSet` because Teams clients that predate the universal
    action model only honour an action's fallback inside one. `drop` is that
    fallback: the body lists every option and says how to type an answer, so a
    client with no button still has a card it can act on.
    """
    return [
        {
            "type": "ActionSet",
            "spacing": "Medium",
            "actions": [
                {
                    "type": "Action.Execute",
                    "title": _action_title(control),
                    "verb": ANSWER_VERB,
                    "data": {
                        _ANSWER_DATA: {
                            "token": token,
                            "position": control.position,
                        }
                    },
                    "fallback": "drop",
                }
                for control in controls
            ],
        }
    ]


def prompt_actions(token: str, labels: Sequence[str]) -> list[dict[str, Any]]:
    """A link prompt's numbers and `Not me`, as `Action.Execute` buttons.

    A press reads back as an option's does (`read_answer_action`), the
    prompt's token and the button's position, which is what a tap on a link
    prompt is read from on every platform. Titled with the label alone, not
    numbered as an option is: the labels are numbers, and "1. 42" offers two.
    The last, `Not me`, is `destructive`, as Slack and Discord draw it.
    """
    return [
        {
            "type": "ActionSet",
            "spacing": "Medium",
            "actions": [
                {
                    "type": "Action.Execute",
                    "title": label,
                    "verb": ANSWER_VERB,
                    "data": {_ANSWER_DATA: {"token": token, "position": position}},
                    **({"style": "destructive"} if position == len(labels) else {}),
                    "fallback": "drop",
                }
                for position, label in enumerate(labels, start=1)
            ],
        }
    ]


def interrupt_action(turn_id: str) -> list[dict[str, Any]]:
    """A status card's stop control, as the one button it carries.

    The turn travels in the press because the card cannot supply it: a queued
    turn's status offers to stop the running turn in front of it, so the turn
    the button ends is not the turn the card is about. Teams puts no limit on
    what an action's data may carry — unlike Telegram's 64 bytes and Discord's
    100 characters — so the id goes whole and the card's own size, which the
    connector measures on the serialised activity, is the only budget it
    spends.

    `destructive` rather than the default, because stopping work is the one
    thing on any Switch card that cannot be undone by pressing something else.
    `drop` for the fallback, in an `ActionSet` so a client that predates the
    universal action model honours it: a reader whose client cannot run the
    button still has `!interrupt`, and the card says so.
    """
    return [
        {
            "type": "ActionSet",
            "spacing": "Medium",
            "actions": [
                {
                    "type": "Action.Execute",
                    "title": INTERRUPT_LABEL,
                    "style": "destructive",
                    "verb": INTERRUPT_VERB,
                    "data": {_INTERRUPT_DATA: {"turn": turn_id}},
                    "fallback": "drop",
                }
            ],
        }
    ]


def invite_card(offers: Sequence[InviteOffer], lines: Sequence[str]) -> dict[str, Any]:
    """The card under one of Switch's notices: an Invite button for each offer
    still open, and under them a line for each one already taken.

    The notice is not in the card. It stays the activity's own text, drawn the
    way every notice Switch posts is, so a notice with buttons reads like one
    without and the card holds only what a press changes. `lines` arrive
    escaped for a TextBlock.

    `Action.Execute` for the reason every Switch button here is one: a press
    reaches the bot with a reply the presser alone sees, which is where a
    refusal is told. `drop` for the fallback, inside an `ActionSet`, so a
    client too old to run one keeps the notice, which says how to invite by
    typing.
    """
    body: list[dict[str, Any]] = []
    if offers:
        body.append(
            {
                "type": "ActionSet",
                "actions": [
                    {
                        "type": "Action.Execute",
                        "title": offer.button_label,
                        "verb": INVITE_VERB,
                        "data": {_INVITE_DATA: {"agent": offer.agent_id}},
                        "fallback": "drop",
                    }
                    for offer in offers
                ],
            }
        )
    body.extend(
        {"type": "TextBlock", "text": line, "wrap": True, "isSubtle": True}
        for line in lines
    )
    return {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": _schema_version(body),
        "fallbackText": "\n".join([*lines, *(offer.button_label for offer in offers)]),
        "body": body,
    }


def _action_title(control: Control) -> str:
    """What the button says: the option's number, and as much of it as fits.

    Numbered because the body numbers it, and a reader looking at "2." in the
    text and "Decline" on a button should not have to work out that they are
    the same choice.
    """
    label = control.label.strip() or f"Option {control.position}"
    room = _MAX_ACTION_TITLE - len(f"{control.position}. ")
    if len(label) > room:
        label = label[: room - 1].rstrip() + "…"
    return f"{control.position}. {label}"


def activity_detail(log: str) -> list[dict[str, Any]]:
    """A turn's activity, folded away under its status with a button to open.

    `Action.ToggleVisibility` is drawn entirely by the reader's own client:
    nothing reaches Switch when it is pressed, so opening the log is local to
    whoever opened it and changes nothing for anyone else reading the same
    message. That is the whole reason to prefer it here — the alternative, a
    button that asks the bot for the log, either rewrites the card everyone can
    see or needs a private reply channel this platform only offers off a
    universal action.

    It costs no schema version either. Hiding and showing elements predates the
    base version by two releases, so a card that only folds still draws on a
    client too old for `Action.Execute`.

    Three elements, because an Adaptive Card action's title is fixed: the open
    button hides itself and reveals the log and the close button, and the close
    button puts all three back. A reader therefore always sees exactly one of
    them, saying what pressing it will do.
    """
    return [
        {
            "type": "ActionSet",
            "id": _SHOW_ID,
            "spacing": "Small",
            "actions": [
                {
                    "type": "Action.ToggleVisibility",
                    "title": _SHOW_TITLE,
                    "targetElements": [
                        {"elementId": _SHOW_ID, "isVisible": False},
                        {"elementId": _DETAIL_ID, "isVisible": True},
                        {"elementId": _HIDE_ID, "isVisible": True},
                    ],
                }
            ],
        },
        {
            "type": "Container",
            "id": _DETAIL_ID,
            "isVisible": False,
            "spacing": "Small",
            "style": "emphasis",
            "items": body_blocks(log, _as_written),
        },
        {
            "type": "ActionSet",
            "id": _HIDE_ID,
            "isVisible": False,
            "spacing": "Small",
            "actions": [
                {
                    "type": "Action.ToggleVisibility",
                    "title": _HIDE_TITLE,
                    "targetElements": [
                        {"elementId": _SHOW_ID, "isVisible": True},
                        {"elementId": _DETAIL_ID, "isVisible": False},
                        {"elementId": _HIDE_ID, "isVisible": False},
                    ],
                }
            ],
        },
    ]


def read_answer_action(value: dict[str, Any]) -> tuple[str, int] | None:
    """The card and the option a press names, or None if it is not ours.

    Read as strictly as it is written. Teams hands back whatever was put in the
    button, plus whatever the client chose to add, so neither half is trusted
    past its shape: the token is resolved against the stored card and the
    position against the form that card was posted with.
    """
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != ANSWER_VERB:
        return None
    data = action.get("data")
    carried = data.get(_ANSWER_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    token = carried.get("token")
    position = carried.get("position")
    if not isinstance(token, str) or not token:
        return None
    if isinstance(position, bool) or not isinstance(position, int) or position < 1:
        return None
    return token, position


def read_interrupt_action(value: dict[str, Any]) -> str | None:
    """The turn a stop press names, or None if the press is not one.

    Read as strictly as the answer beside it, and what comes back is a claim
    rather than a fact: the session a press stops is the one behind the card
    the press arrived on, and this says only which of that session's turns the
    button was drawn against.
    """
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != INTERRUPT_VERB:
        return None
    data = action.get("data")
    carried = data.get(_INTERRUPT_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    turn_id = carried.get("turn")
    if not isinstance(turn_id, str) or not turn_id:
        return None
    return turn_id


def _read_card_button(value: dict[str, Any]) -> tuple[str, str] | None:
    """The action id and value a card button press carries, or None if not one.

    Only shape is checked here: core matches both against the buttons the
    card on that message actually drew."""
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != CARD_BUTTON_VERB:
        return None
    data = action.get("data")
    carried = data.get(_CARD_BUTTON_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    action_id = carried.get("action")
    pressed = carried.get("value")
    if not isinstance(action_id, str) or not action_id.startswith(UI_ACTION_PREFIX):
        return None
    if not isinstance(pressed, str) or not pressed:
        return None
    return action_id, pressed


def _read_invite_button(value: dict[str, Any]) -> str | None:
    """The agent an Invite press names, or None if the press is not one.

    Only shape is checked here: core looks the agent up, and the presser is
    held to the rule `!invite-agent` is."""
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != INVITE_VERB:
        return None
    data = action.get("data")
    carried = data.get(_INVITE_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    agent_id = carried.get("agent")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    return agent_id


def read_press(value: dict[str, Any]) -> tuple[str, str] | None:
    """The Switch action a press carries and what it names, or None if not ours.

    The kinds of button that arrive here name different things — an option's
    press names the card, a stop names the turn, an Invite names the agent —
    but they leave by the same door, because what happens next is the same for
    all of them: hand the press to the shared inbound path and answer the
    invoke with whatever came back.
    """
    turn_id = read_interrupt_action(value)
    if turn_id is not None:
        return INTERRUPT_ACTION, turn_id
    button = _read_card_button(value)
    if button is not None:
        return button
    agent_id = _read_invite_button(value)
    if agent_id is not None:
        return INVITE_ACTION, agent_id
    answer = read_answer_action(value)
    if answer is None:
        return None
    token, position = answer
    return position_action(position), token


def _schema_version(below: list[dict[str, Any]]) -> str:
    """The oldest schema that can draw this card.

    Worth working out rather than assuming, because a client too old for the
    version a card names drops the whole card and shows `fallbackText`.
    `Action.Execute`, tables, charts and code are what need the newer schema,
    so a card that merely folds its log away asks for no more than a plain
    message does — unless the log it folds away has code or a table in it.
    """
    for element in below:
        kind = element.get("type", "")
        if kind in ("Table", "CodeBlock") or kind.startswith("Chart."):
            return _ACTION_VERSION
        for action in element.get("actions", ()):
            if action.get("type") == "Action.Execute":
                return _ACTION_VERSION
        if _schema_version(element.get("items", [])) == _ACTION_VERSION:
            return _ACTION_VERSION
    return _BASE_VERSION


def _avatar_column(agent: AgentRendering) -> list[dict[str, Any]]:
    if agent.icon_url is None:
        return []
    return [
        {
            "type": "Column",
            "width": "auto",
            "items": [
                {
                    "type": "Image",
                    "url": agent.icon_url,
                    "size": "Small",
                    "style": "Person",
                    "altText": agent.field_label,
                }
            ],
        }
    ]


def agent_message_card(
    agent: AgentRendering,
    body: str,
    mentions: list[dict[str, Any]],
    below: list[dict[str, Any]],
) -> dict[str, Any]:
    """An Adaptive Card that labels a message with the sending agent's identity.

    Teams has a single bot identity and no per-message username override (unlike
    Slack), so each Switch agent is presented as a card whose header carries the
    agent's avatar + name, with the message body beneath. ``body`` should already
    be run through ``translate_outbound`` (Adaptive Card TextBlocks render a
    markdown subset: bold, italic, links, lists).

    ``agent`` is resolved by the caller — one lookup gives the label, its escaped
    form and the icon — because resolving it is async and this builder is not.
    Which form goes where is the point of taking the whole rendering: the header
    is an ordinary TextBlock and so renders the markdown subset, while
    ``altText`` is read out verbatim by a screen reader.

    The body becomes one TextBlock per line rather than one for the whole of it
    — see ``body_blocks`` for why. ``fallbackText`` keeps the body as it came
    in, because nothing renders it as a card.

    ``mentions`` are Bot Framework mention entities matching ``<at>`` markup in
    ``body``. A card carries them under ``msteams`` rather than on the activity,
    and without them the markup renders as inert text and the person is never
    notified.

    ``below`` are card elements appended under the body — an open request
    card's option buttons, or an ended turn's folded-away log, and an empty list
    for everything else. They set the schema version between them, because what
    a card needs to be drawn is decided by what is in it."""
    return agent_card(agent, body, mentions, [*body_blocks(body, _as_written), *below])


def agent_card(
    agent: AgentRendering,
    body: str,
    mentions: list[dict[str, Any]],
    content: list[dict[str, Any]],
) -> dict[str, Any]:
    """The agent's header with `content` under it, and `body` as the text a
    surface that cannot draw the card shows instead."""
    header = {
        "type": "ColumnSet",
        "columns": [
            *_avatar_column(agent),
            {
                "type": "Column",
                "width": "stretch",
                "verticalContentAlignment": "Center",
                "items": [
                    {
                        "type": "TextBlock",
                        "text": agent.body_label,
                        "weight": "Bolder",
                        "wrap": True,
                        "spacing": "None",
                    }
                ],
            },
        ],
    }
    return _card(f"{agent.body_label}: {body}", mentions, [header, *content])


def notice_card(
    body: str,
    fallback_text: str,
    mentions: list[dict[str, Any]],
    expires_at: datetime | None,
    buttons: list[dict[str, Any]],
) -> dict[str, Any]:
    """A notice in the bridge's own voice, with `buttons` under it: no agent
    header, since the bot's own name and picture already head the message.

    `body` is already rendered. Its inline code spans are drawn as their
    plain, defused content (`_code_spans_as_text`), since a TextBlock shows
    their backticks; its fenced code is a `CodeBlock` as anywhere else. When
    it `expires_at` is written for Teams to show in each reader's own time
    zone; nothing outside the card reads that form, so it is not in
    `fallback_text`, which is what a surface that cannot draw the card shows
    instead, as given."""
    expiry = (
        []
        if expires_at is None
        else [
            {
                "type": "TextBlock",
                "text": "Expires at {{TIME("
                + expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                + ")}}",
                "isSubtle": True,
                "wrap": True,
                "spacing": "Small",
            }
        ]
    )
    return _card(
        fallback_text,
        mentions,
        [*body_blocks(body, _code_spans_as_text), *expiry, *buttons],
    )


def _card(
    fallback_text: str,
    mentions: list[dict[str, Any]],
    body: list[dict[str, Any]],
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": _schema_version(body),
        # Plain-text representation for surfaces that can't render the card
        # inline (mobile, notification toasts, copy-link/search previews); its
        # absence is what makes Teams show the "cards.unsupported" placeholder.
        "fallbackText": preview(fallback_text),
        "body": body,
    }
    if mentions:
        card["msteams"] = {"entities": mentions}
    return card


def card_attachment(card: dict[str, Any]) -> dict[str, Any]:
    """Wrap an Adaptive Card as a Bot Framework activity attachment."""
    return {"contentType": ADAPTIVE_CARD_CONTENT_TYPE, "content": card}


def _table(
    headers: list[str],
    rows: list[list[str]],
    align: Sequence[str] | None,
    text: Callable[[str], str],
) -> dict[str, Any]:
    return {
        "type": "Table",
        "columns": [{"width": 1} for _ in headers]
        if align is None
        else [{"width": 1, "horizontalCellContentAlignment": a.title()} for a in align],
        "rows": [
            {
                "type": "TableRow",
                "cells": [
                    {
                        "type": "TableCell",
                        "items": [{"type": "TextBlock", "text": text(c), "wrap": True}],
                    }
                    for c in row
                ],
            }
            for row in [headers, *rows]
        ],
    }


def _chart(props: ChartProps, text: Callable[[str], str]) -> dict[str, Any]:
    """A chart element, falling back to its data as a table on a client that
    draws no charts. Teams has no area chart, so an area is drawn as a line."""
    chart = props.chart
    if isinstance(chart, PieChart):
        return {
            "type": "Chart.Pie",
            "title": props.title,
            "data": [{"legend": s.label, "value": s.value} for s in chart.segments],
            "fallback": _table(
                ["", props.title],
                [[s.label, f"{s.value:g}"] for s in chart.segments],
                None,
                text,
            ),
        }
    element: dict[str, Any] = {
        "type": "Chart.VerticalBar.Grouped" if chart.type == "bar" else "Chart.Line",
        "title": props.title,
        "data": [
            {
                "legend": s.name,
                "values": [
                    {"x": c, "y": v}
                    for c, v in zip(chart.categories, s.values, strict=True)
                ],
            }
            for s in chart.series
        ],
        "fallback": _table(
            [chart.xLabel or "", *(s.name for s in chart.series)],
            [
                [c, *(f"{s.values[i]:g}" for s in chart.series)]
                for i, c in enumerate(chart.categories)
            ],
            None,
            text,
        ),
    }
    if chart.xLabel:
        element["xAxisTitle"] = chart.xLabel
    if chart.yLabel:
        element["yAxisTitle"] = chart.yLabel
    return element


def _card_action(
    props: ButtonProps | LinkButtonProps, positions: dict[str, int]
) -> dict[str, Any]:
    """A card's button. `positions` say where `card_buttons` puts each
    button, which names it in its press when its value is too long to
    carry."""
    if isinstance(props, LinkButtonProps):
        return {"type": "Action.OpenUrl", "title": props.label, "url": props.url}
    action_id, value = button_action(props)
    if len(value) > _VALUE_IN_PRESS_MAX:
        position = positions[props.id]
        action_id, value = f"{UI_POSITION_PREFIX}{position}", str(position)
    action: dict[str, Any] = {
        "type": "Action.Execute",
        "title": props.label,
        "verb": CARD_BUTTON_VERB,
        "data": {_CARD_BUTTON_DATA: {"action": action_id, "value": value}},
        "fallback": "drop",
    }
    if props.style == "primary":
        action["style"] = "positive"
    elif props.style == "danger":
        action["style"] = "destructive"
    return action


def ui_spec_elements(spec: UISpec, text: Callable[[str], str]) -> list[dict[str, Any]]:
    """A card (`ui_spec`) as Adaptive Card elements, in one flat list so they
    sit under the agent's header like a message body does.

    `text` renders a string the card's author wrote for a TextBlock or a
    FactSet, which Teams reads as markdown; it is applied to every such string.
    Chart labels, image alt text and button titles are not markdown and go as
    written. A Divider draws as a separator above the element after it."""
    out: list[dict[str, Any]] = []
    separate = False
    positions = {b.id: n for n, b in enumerate(card_buttons(spec), 1)}

    def add(*elements: dict[str, Any]) -> None:
        nonlocal separate
        for element in elements:
            if separate:
                element["separator"] = True
                separate = False
            out.append(element)

    def walk(key: str) -> None:
        nonlocal separate
        element = spec.elements[key]
        p = element.props
        if isinstance(p, CardProps):
            if p.title:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.title),
                        "size": "Large",
                        "weight": "Bolder",
                        "wrap": True,
                    }
                )
            if p.subtitle:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.subtitle),
                        "isSubtle": True,
                        "wrap": True,
                        "spacing": "None",
                    }
                )
            if p.imageUrl:
                add({"type": "Image", "url": p.imageUrl, "altText": p.title or ""})
        elif isinstance(p, TextProps):
            style: dict[str, Any] = (
                {"isSubtle": True}
                if p.style == "muted"
                else {"weight": "Bolder"}
                if p.style == "bold"
                else {}
            )
            add(
                *(
                    {**b, **style} if b["type"] == "TextBlock" else b
                    for b in body_blocks(p.content, text)
                )
            )
            return
        elif isinstance(p, FieldsProps):
            add(
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": text(f.label), "value": text(f.value)}
                        for c in element.children
                        if isinstance(f := spec.elements[c].props, FieldProps)
                    ],
                }
            )
            return
        elif isinstance(p, TableProps):
            add(_table(p.headers, p.rows, p.align, text))
            if p.caption:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.caption),
                        "isSubtle": True,
                        "wrap": True,
                        "spacing": "Small",
                    }
                )
            return
        elif isinstance(p, ChartProps):
            add(_chart(p, text))
            return
        elif isinstance(p, DividerProps):
            separate = True
            return
        elif isinstance(p, ImageProps):
            add({"type": "Image", "url": p.url, "altText": p.alt})
            return
        elif isinstance(p, ActionsProps):
            add(
                {
                    "type": "ActionSet",
                    "actions": [
                        _card_action(b, positions)
                        for c in element.children
                        if isinstance(
                            b := spec.elements[c].props, ButtonProps | LinkButtonProps
                        )
                    ],
                }
            )
            return
        for child in element.children:
            walk(child)

    walk(spec.root)
    return out


def fit_card(
    content: list[dict[str, Any]], size: Callable[[list[dict[str, Any]]], int]
) -> list[dict[str, Any]]:
    """`content` cut down until the activity `size` measures it in fits what
    the connector accepts, each cut shown to the reader and named in a
    warning, so a card is never refused for its size.

    In order, stopping as soon as it fits: a chart's fallback table becomes a
    line naming the chart; the table keeps the rows that fit, with a line
    under it saying how many more there are; long text is cut short with
    "…"; and last, the parts of the card that still do not fit are left off
    its end, with a line saying how many.

    `size` measures the whole activity the content goes in — the settled
    redraw too, for a card that has one — by the connector's own metric."""
    if size(content) <= _FIT_LIMIT:
        return content
    charts = [_without_chart_table(element) for element in content]
    if charts != content:
        logger.warning(
            "A Teams card is over the size limit: the table behind each chart, "
            "for clients that draw no charts, is left off"
        )
        content = charts
        if size(content) <= _FIT_LIMIT:
            return content
    table = next(
        (at for at, element in enumerate(content) if element["type"] == "Table"),
        None,
    )
    if table is not None and len(content[table]["rows"]) > 1:
        rows = len(content[table]["rows"]) - 1
        kept = _most(rows, lambda n: size(_table_rows(content, table, n)))
        content = _table_rows(content, table, kept)
        logger.warning(
            "A Teams card is over the size limit: its table shows %d of %d rows",
            kept,
            rows,
        )
        if size(content) <= _FIT_LIMIT:
            return content
    longest = max(map(_longest_text, content), default=0)
    if longest > _SHORTEST_CUT:
        cut = _SHORTEST_CUT + _most(
            longest - _SHORTEST_CUT,
            lambda n: size([_cut(e, _SHORTEST_CUT + n) for e in content]),
        )
        content = [_cut(element, cut) for element in content]
        logger.warning(
            "A Teams card is over the size limit: its text is cut to %d "
            "characters a block",
            cut,
        )
        if size(content) <= _FIT_LIMIT:
            return content
    # Buttons are what make the card worth posting as a card, so they are the
    # last thing left off.
    for spared in ({"ActionSet"}, set()):
        parts = sum(element["type"] not in spared for element in content)
        kept = _most(parts, lambda n: size(_first_parts(content, n, spared)))
        if size(_first_parts(content, kept, spared)) <= _FIT_LIMIT:
            break
    logger.warning(
        "A Teams card is over the size limit: %d of its %d parts are left off",
        parts - kept,
        parts,
    )
    return _first_parts(content, kept, spared)


def _most(top: int, size: Callable[[int], int]) -> int:
    """The largest n from 0 to `top` whose `size(n)` fits, `size` growing
    with n; 0 when none does."""
    low, high = 0, top
    while low < high:
        middle = (low + high + 1) // 2
        if size(middle) <= _FIT_LIMIT:
            low = middle
        else:
            high = middle - 1
    return low


def _note(text: str) -> dict[str, Any]:
    return {
        "type": "TextBlock",
        "text": text,
        "isSubtle": True,
        "wrap": True,
        "spacing": "Small",
    }


def _without_chart_table(element: dict[str, Any]) -> dict[str, Any]:
    if not element["type"].startswith("Chart.") or not isinstance(
        element.get("fallback"), dict
    ):
        return element
    return {
        **element,
        "fallback": _note(f"{element['title']} (a chart this client cannot draw)"),
    }


def _table_rows(
    content: list[dict[str, Any]], at: int, kept: int
) -> list[dict[str, Any]]:
    """`content` with the table at `at` showing its first `kept` rows below
    its header, and saying how many more there are."""
    table = content[at]
    more = len(table["rows"]) - 1 - kept
    if more == 0:
        return content
    return [
        *content[:at],
        {**table, "rows": table["rows"][: kept + 1]},
        _note(f"… {more} more row{'s' if more != 1 else ''} in Switch"),
        *content[at + 1 :],
    ]


def _first_parts(
    content: list[dict[str, Any]], kept: int, spared: set[str]
) -> list[dict[str, Any]]:
    """`content` with only its first `kept` parts, besides those of the
    `spared` types, which all stay; a line where the first part left off
    was says how many are."""
    more = sum(element["type"] not in spared for element in content) - kept
    if more == 0:
        return content
    note: dict[str, Any] | None = _note(
        f"… {more} more part{'s' if more != 1 else ''} of this card "
        f"{'are' if more != 1 else 'is'} in Switch"
    )
    out: list[dict[str, Any]] = []
    for element in content:
        if element["type"] in spared:
            out.append(element)
        elif kept:
            out.append(element)
            kept -= 1
        elif note is not None:
            out.append(note)
            note = None
    return out


def _longest_text(element: dict[str, Any]) -> int:
    """The longest of the texts `_cut` would shorten in `element`."""
    kind = element["type"]
    if kind == "TextBlock":
        return len(element["text"])
    if kind == "CodeBlock":
        return len(element["codeSnippet"])
    if kind == "RichTextBlock":
        return max((len(run["text"]) for run in element["inlines"]), default=0)
    if kind == "FactSet":
        return max(
            (len(fact[key]) for fact in element["facts"] for key in ("title", "value")),
            default=0,
        )
    if kind == "Image":
        return len(element.get("altText", ""))
    return 0


def _cut(element: dict[str, Any], longest: int) -> dict[str, Any]:
    """`element` with each text in it longer than `longest` cut short."""
    kind = element["type"]
    if kind == "TextBlock":
        return {**element, "text": _shortened(element["text"], longest)}
    if kind == "CodeBlock":
        code = _shortened(element["codeSnippet"], longest)
        return {**element, "codeSnippet": code, "fallback": _monospace(code)}
    if kind == "RichTextBlock":
        return {
            **element,
            "inlines": [
                {**run, "text": _shortened(run["text"], longest)}
                for run in element["inlines"]
            ],
        }
    if kind == "FactSet":
        return {
            **element,
            "facts": [
                {key: _shortened(value, longest) for key, value in fact.items()}
                for fact in element["facts"]
            ],
        }
    if kind == "Image" and "altText" in element:
        return {**element, "altText": _shortened(element["altText"], longest)}
    return element


def settle_card(card: dict[str, Any], line: str) -> dict[str, Any]:
    """The card with every button that answers it taken off and `line` under
    it, so it cannot be answered twice. Link buttons stay."""
    body: list[dict[str, Any]] = []
    for element in card["body"]:
        if element.get("type") == "ActionSet":
            links = [
                a
                for a in element.get("actions") or []
                if a.get("type") == "Action.OpenUrl"
            ]
            if not links:
                continue
            element = {**element, "actions": links}
        body.append(element)
    body.append({"type": "TextBlock", "text": line, "wrap": True, "isSubtle": True})
    return {**card, "body": body}
