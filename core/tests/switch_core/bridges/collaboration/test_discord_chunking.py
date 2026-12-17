from __future__ import annotations

import pytest

from switch_core.bridges.collaboration.chunking import (
    FencedCode,
    _hard_wrap,
    split_fenced_code,
    split_markdown,
)
from switch_core.bridges.collaboration.discord.chunking import (
    MAX_MESSAGE,
    chunk_message,
)


def test_message_at_the_limit_is_not_split() -> None:
    exact = "x" * MAX_MESSAGE
    assert chunk_message(exact) == [exact]


def _only_an_empty_fence(chunk: str) -> bool:
    lines = chunk.split("\n")
    return len(lines) == 2 and lines[0].startswith("```") and lines[1].strip() == "```"


@pytest.mark.parametrize("language", ["", "python", "typescriptreact"])
@pytest.mark.parametrize("length", [1950, 1985, 1990, 1999, 2000, 5000])
def test_a_long_line_inside_a_code_block_fits_every_part(
    language: str, length: int
) -> None:
    # A line wrapped to the old budget filled a part that already started with
    # the reopened fence, so the next flush emitted that fence on its own and
    # the part after it overshot the cap by the language's length.
    body = f"intro\n```{language}\n" + "z" * length + "\nshort\n```\noutro"

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks), [len(c) for c in chunks]
    assert not any(_only_an_empty_fence(c) for c in chunks)
    assert all(c.count("```") % 2 == 0 for c in chunks)
    assert "".join(chunks).count("z") == length


def test_a_code_block_ending_at_a_part_boundary_does_not_reopen() -> None:
    # The block's own closing line, trailing spaces and all, would not fit, so
    # the part's closing fence stands in for it and the next part starts
    # outside the block.
    code = "\n".join("a" * 99 for _ in range(19))
    body = "```\n" + code + "\n" + "b" * 92 + "\n```  \nafter"

    chunks = chunk_message(body)

    assert len(chunks) == 2
    assert not any(_only_an_empty_fence(c) for c in chunks)
    assert chunks[0].endswith("b" * 92 + "\n```")
    assert chunks[1] == "after"


def _render(part: str) -> tuple[list[str], list[str], bool]:
    """How a part's lines render under CommonMark's fence rules: the lines in
    code, the lines outside it, and whether a block is still open at the end.

    Written out here rather than borrowed from the splitter, so a mistake in
    the splitter's own reading of fences cannot hide in the check."""
    code: list[str] = []
    prose: list[str] = []
    fence: tuple[str, int] | None = None
    for line in part.split("\n"):
        text = line.lstrip(" ")
        indent = len(line) - len(text)
        char = text[:1]
        run = len(text) - len(text.lstrip(char)) if char in ("`", "~") else 0
        after = text[run:]
        if fence is None:
            if indent <= 3 and run >= 3 and not (char == "`" and "`" in after):
                fence = (char, run)
            else:
                prose.append(line)
        elif indent <= 3 and char == fence[0] and run >= fence[1] and not after.strip():
            fence = None
        else:
            code.append(line)
    return code, prose, fence is not None


# Crafted text once sent the splitter into a loop that never returned, so these
# are held to a timeout: a regression fails here rather than hanging the run.


@pytest.mark.timeout(10)
def test_a_fence_run_with_no_safe_cut_is_cut_at_the_budget() -> None:
    line = "x" + "~" * 500

    pieces = _hard_wrap(line, 100, in_code=False)

    assert all(len(p) <= 100 for p in pieces), [len(p) for p in pieces]
    assert "".join(p.lstrip(" ") for p in pieces) == line
    # A later piece made only of tildes would open a block; indented four
    # spaces it is text.
    assert all(p.startswith("    ~") for p in pieces[1:])


@pytest.mark.timeout(10)
@pytest.mark.parametrize("in_code", [False, True], ids=["prose", "code"])
@pytest.mark.parametrize(
    "line",
    ["~" * 500, "`" * 500, "a " + "~" * 500, "```x" + "`" * 500],
    ids=["tildes", "backticks", "after-a-word", "after-a-span-opener"],
)
def test_every_over_long_fence_run_is_wrapped_within_the_budget(
    line: str, in_code: bool
) -> None:
    pieces = _hard_wrap(line, 100, in_code=in_code)

    assert all(0 < len(p) <= 100 for p in pieces), [len(p) for p in pieces]
    assert "".join(pieces).replace(" ", "") == line.replace(" ", "")
    assert all(p.startswith("    ") for p in pieces[1:])


@pytest.mark.timeout(10)
def test_a_run_of_fence_characters_inside_a_code_block_fits_every_part() -> None:
    body = "```\n" + "~" * 5000 + "\n```"

    chunks = split_markdown(body, 100)

    assert all(len(c) <= 100 for c in chunks), [len(c) for c in chunks]
    assert "".join(chunks).count("~") == 5000


@pytest.mark.timeout(10)
@pytest.mark.parametrize("fence", ["```", "~~~"], ids=["backtick", "tilde"])
def test_a_wrapped_run_of_the_block_s_own_fence_does_not_close_it(
    fence: str,
) -> None:
    # Cut where it falls, the run left later pieces made only of the fence's
    # character: each closed the reopened block, the code after it rendered as
    # prose, and the part's closing fence opened a block that never closed.
    code = [f"line {i}" for i in range(10)]
    body = f"{fence}\nx" + fence[0] * 500 + "\n" + "\n".join(code) + f"\n{fence}"

    chunks = split_markdown(body, 200)

    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks), [len(c) for c in chunks]
    rendered = [_render(c) for c in chunks]
    assert not any(still_open for _, _, still_open in rendered)
    assert not any(prose for _, prose, _ in rendered), [p for _, p, _ in rendered]
    in_code = [line for lines, _, _ in rendered for line in lines]
    assert [line for line in in_code if line.startswith("line ")] == code
    assert "".join(in_code).count(fence[0]) == 500


@pytest.mark.timeout(10)
@pytest.mark.parametrize("char", ["`", "~"], ids=["backtick", "tilde"])
def test_a_wrapped_run_of_fence_characters_outside_a_block_opens_none(
    char: str,
) -> None:
    body = "intro\nx" + char * 500 + "\nafter"

    chunks = split_markdown(body, 200)

    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks), [len(c) for c in chunks]
    rendered = [_render(c) for c in chunks]
    assert not any(lines for lines, _, _ in rendered), [c for c, _, _ in rendered]
    assert not any(still_open for _, _, still_open in rendered)
    assert "".join(chunks).count(char) == 500


@pytest.mark.timeout(10)
@pytest.mark.parametrize("marker", ["~" * 3000, "`" * 3000], ids=["tilde", "backtick"])
def test_a_fence_too_long_to_reopen_is_split_as_plain_text(marker: str) -> None:
    # Closing and reopening a fence longer than the limit cannot fit in any
    # part, so its block is split like prose rather than into parts that each
    # overshoot the cap, and none of its fences opens a block.
    lines = "\n".join(f"line {i}" for i in range(400))
    body = f"{marker}\n{lines}\n```js\n{marker}"

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks), [len(c) for c in chunks]
    assert "".join(chunks).replace("\n", "").replace(" ", "") == body.replace(
        "\n", ""
    ).replace(" ", "")
    assert not any(_render(c)[0] or _render(c)[2] for c in chunks)


# ── split_fenced_code: the same fences, read for what is code ────────────────


@pytest.mark.parametrize(
    "content",
    [
        "no fences here",
        "a\n```py\nx\n```\nb",
        "```\nleft open\n\nto the end",
        "  ```js\n  indented\n    more\n  ```",
        "~~~\n```\n~~~\n````\n``\n````",
        "    ```\nnot a fence",
    ],
)
def test_the_parts_join_back_into_the_text(content: str) -> None:
    parts = split_fenced_code(content)

    assert "\n".join(p.source if isinstance(p, FencedCode) else p for p in parts) == (
        content
    )


def test_a_block_carries_its_info_and_its_code() -> None:
    assert split_fenced_code("say:\n```python title\nprint(1)\n```\ndone") == [
        "say:",
        FencedCode(
            source="```python title\nprint(1)\n```",
            info="python title",
            code="print(1)",
        ),
        "done",
    ]


def test_an_indented_fence_takes_its_indentation_off_the_code() -> None:
    [block] = split_fenced_code("  ```\n  a\n    b\nc\n  ```")

    assert isinstance(block, FencedCode)
    assert block.code == "a\n  b\nc"


def test_a_fence_left_open_is_code_to_the_end() -> None:
    [prose, block] = split_fenced_code("x\n~~~\ncode\n```\nmore")

    assert prose == "x"
    assert isinstance(block, FencedCode)
    assert block.code == "code\n```\nmore"


def test_a_one_line_span_and_an_indented_run_open_nothing() -> None:
    assert split_fenced_code("```npm test```\n    ```\nplain") == [
        "```npm test```\n    ```\nplain"
    ]
