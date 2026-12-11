"""Splitting a rendered Telegram body across messages.

The rule is separated from the adapter (as Discord's is) because it is pure and
the interesting cases are all about markup surviving a cut, which needs no bot,
no network and no event loop.
"""

from __future__ import annotations

import re

import pytest

from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.chunking import (
    MAX_MESSAGE,
    chunk_message,
    closing_tags,
    open_tags,
    safe_split,
)


def _render(markdown: str) -> str:
    """Markdown through the adapter's translation, which is what gets split."""
    adapter = TelegramAdapter(
        config=TelegramConnectionConfig(bot_token="t", bot_username="b")
    )
    return adapter.translate_outbound(markdown)


def _tags_balanced(text: str) -> bool:
    stack: list[str] = []
    for match in re.finditer(r"<(/?)([a-z][a-z0-9-]*)[^>]*>", text):
        if match.group(1):
            if not stack or stack[-1] != match.group(2):
                return False
            stack.pop()
        else:
            stack.append(match.group(2))
    return not stack


def _visible(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).replace("\n", "")


@pytest.mark.parametrize(
    ("name", "markdown"),
    [
        ("code block", "```\n" + "x" * 9000 + "\n```"),
        ("bold run", "**" + "word " * 1200 + "**"),
        ("bulleted list", "\n".join(f"- **item {i}** padding" for i in range(300))),
        ("link text", "[" + "L" * 5000 + "](https://e.com)"),
        ("unformatted", "y" * 10000),
    ],
)
def test_a_split_never_leaves_broken_markup(name: str, markdown: str) -> None:
    # A cut landing inside the formatting makes Telegram reject *both* halves,
    # so a long code block — the most common thing an agent posts — arrives
    # completely unformatted. Tags open at a cut are closed and reopened.
    chunks = chunk_message(_render(markdown))

    assert all(len(c) <= 4096 for c in chunks), name
    assert all(_tags_balanced(c) for c in chunks), name


def test_a_split_code_block_resumes_as_a_code_block() -> None:
    chunks = chunk_message(_render("```\n" + "x" * 9000 + "\n```"))

    assert len(chunks) > 1
    assert chunks[0].endswith("</pre>")
    assert chunks[1].startswith("<pre>")


def test_splitting_loses_no_text() -> None:
    body = _render("**Report**\n\n" + "\n".join(f"- line {i}" for i in range(700)))

    chunks = chunk_message(body)

    # `_visible` drops newlines, so this is about characters surviving; the
    # newline accounting is asserted separately below.
    assert _visible("".join(chunks)) == _visible(body)


def test_a_body_at_exactly_the_cap_is_left_whole() -> None:
    assert chunk_message("a" * 4096) == ["a" * 4096]


def test_markup_too_deep_to_split_degrades_to_plain_text() -> None:
    # Forcing a cut here severed a tag mid-character and put a bare `<` on the
    # wire, which Telegram rejects — and the plain-text retry could not
    # recognise the fragment as a tag either, so the text was mangled too.
    body = "".join(f"<b>text{i} " for i in range(2000))

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert all(_tags_balanced(c) for c in chunks)
    assert not any(re.search(r"<[a-z]*$", c) for c in chunks)
    assert _visible("".join(chunks)).replace("\n", "") == _visible(body).replace(
        "\n", ""
    )


def test_a_tag_longer_than_a_whole_message_still_carries_its_text() -> None:
    # No split keeps this markup, so it goes as text — but the link target is
    # the part a reader cannot recover, so it is spelled out rather than lost.
    body = _render("[click](https://example.com/" + "a" * 4090 + ")")

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert "click" in chunks[0]
    assert "example.com" in "".join(chunks)


def test_a_blank_line_at_a_boundary_is_not_swallowed() -> None:
    # Only the single newline the cut is made on is the separator; stripping the
    # run would merge two paragraphs into one.
    body = _render("para one\n\n" + "x" * 4200 + "\n\npara two")

    chunks = chunk_message(body)

    assert any("\n\n" in c for c in chunks)


def test_splitting_a_list_loses_only_the_separator_newlines() -> None:
    body = _render("\n".join(f"- **Item {i}**: text" for i in range(2000)))

    chunks = chunk_message(body)

    plain = re.sub(r"<[^>]+>", "", body)
    lost = plain.count("\n") - sum(
        re.sub(r"<[^>]+>", "", c).count("\n") for c in chunks
    )
    # Exactly one per boundary — each piece is its own message.
    assert lost == len(chunks) - 1


_ENTITY_FRAGMENT = re.compile(r"&[a-zA-Z#0-9]*$|^[a-zA-Z#0-9]*;")


@pytest.mark.parametrize(
    ("entity", "offset"),
    [
        (entity, offset)
        for entity in ["&lt;", "&gt;", "&amp;", "&quot;", "&#39;", "&#128512;"]
        for offset in range(1, len(entity))
    ],
)
def test_a_cut_never_lands_inside_an_entity(entity: str, offset: int) -> None:
    # The body is already Telegram HTML, so `<` is `&lt;`. A cut through one
    # leaves a bare `&` that Telegram refuses and a stray `lt;` after it.
    text = "x" * (MAX_MESSAGE - offset) + entity + "y" * 50

    cut = safe_split(text, MAX_MESSAGE)

    assert cut == MAX_MESSAGE - offset
    assert text[cut:].startswith(entity)


def test_a_long_body_of_entities_splits_between_them() -> None:
    # Unformatted, so the plain splitter sees it too.
    body = _render("a<b " * 3000)
    assert "&lt;" in body

    chunks = chunk_message(body)

    assert len(chunks) > 1
    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    for chunk in chunks:
        assert not _ENTITY_FRAGMENT.search(chunk), chunk[-12:]
    assert "".join(chunks) == body


def test_entities_in_markup_too_deep_to_keep_are_not_split() -> None:
    body = "".join(f"<b>&lt;{i}&gt; " for i in range(1500))

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    for chunk in chunks:
        assert not _ENTITY_FRAGMENT.search(chunk), chunk[-12:]


def test_backing_up_across_closing_tags_still_respects_cap() -> None:
    # Backing up to fit the open-tag closers can cross `</b>` tags that were
    # previously before the cut, leaving more tags open at the earlier cut.
    body = (
        "<b>" * 100
        + "a" * 3400
        + "</b>" * 50
        + "<i>"
        + "b" * 1000
        + "</i>"
        + "</b>" * 50
    )

    chunks = chunk_message(body)

    assert len(chunks) > 1
    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert all(_tags_balanced(c) for c in chunks)
    assert _visible("".join(chunks)) == _visible(body)


def test_backing_up_into_deep_unclosed_tags_degrades_within_cap() -> None:
    body = "<b>" * 800 + "a" * 100 + "</b>" * 400 + "a" * 1000

    chunks = chunk_message(body)

    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert all(_tags_balanced(c) for c in chunks)
    assert _visible("".join(chunks)) == _visible(body)


def test_a_cut_never_lands_on_a_newline_inside_a_tag() -> None:
    body = "a" * 3000 + '<a\nhref="https://example.com">' + "b" * 2000 + "</a>"

    cut = safe_split(body, MAX_MESSAGE)
    chunks = chunk_message(body)

    assert cut == MAX_MESSAGE
    assert len(chunks) == 2
    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert all(_tags_balanced(c) for c in chunks)
    assert not any(c.endswith("<a") for c in chunks)
    assert _visible("".join(chunks)) == _visible(body)


def test_safe_split_skips_tag_newline_to_earlier_line_break() -> None:
    body = (
        "a" * 2500
        + "\n"
        + "a" * 500
        + '<a\nhref="https://example.com">'
        + "b" * 2000
        + "</a>"
    )

    cut = safe_split(body, MAX_MESSAGE)

    assert cut == 2500


@pytest.mark.parametrize(
    ("open_tag", "close_tag"),
    [
        ("<tg-spoiler>", "</tg-spoiler>"),
        ('<tg-emoji emoji-id="5368324170671202286">', "</tg-emoji>"),
        ("<expandable-blockquote>", "</expandable-blockquote>"),
    ],
)
def test_hyphenated_telegram_tags_close_and_reopen_intact(
    open_tag: str, close_tag: str
) -> None:
    body = open_tag + "x" * 4090 + close_tag

    assert open_tags(open_tag + "x") == [(close_tag[2:-1], open_tag)]
    assert closing_tags(open_tag + "x") == close_tag
    assert open_tags(body) == []

    chunks = chunk_message(body)

    assert len(chunks) == 2
    assert all(len(c) <= MAX_MESSAGE for c in chunks)
    assert all(_tags_balanced(c) for c in chunks)
    assert chunks[0].endswith(close_tag)
    assert chunks[1].startswith(open_tag)
    assert _visible("".join(chunks)) == _visible(body)
