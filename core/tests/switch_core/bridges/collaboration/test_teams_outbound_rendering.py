"""CHOO-2067 — what an agent's message looks like once it reaches Teams.

Three faults, all seen in one screenshot from switch-dev: a Slack-shaped
`<@28:11111111-…>` printed at the reader, an `@name` that highlighted nobody,
and a heading running into the line beneath it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import AgentRendering
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
    _hard_wrap,
)
from switch_core.bridges.collaboration.teams.cards import (
    agent_message_card,
    card_attachment,
    preview,
)
from switch_core.bridges.collaboration.teams.connector import checked_payload

_RENDERING = AgentRendering(
    field_label="james", body_label="james", icon_url="http://icon", is_agent=True
)


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _adapter(**targets: str) -> TeamsAdapter:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-9",
            team_id="team-7",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    if targets:
        adapter.prime_mention_targets(dict(targets))
    return adapter


# ── @mentions ────────────────────────────────────────────────────────────────


def test_a_known_person_becomes_real_mention_markup() -> None:
    adapter = _adapter(alice="aad-alice")

    assert adapter.translate_outbound("hi @alice") == "hi <at>alice</at>"


def test_inline_code_mentions_stay_literal() -> None:
    adapter = _adapter(alice="aad-alice")

    assert (
        adapter.translate_outbound("hi @alice, try `@alice status`")
        == "hi <at>alice</at>, try `@alice status`"
    )


def test_the_markup_is_matched_by_an_entity_or_it_highlights_nobody() -> None:
    adapter = _adapter(alice="aad-alice")
    body = adapter.translate_outbound("hi @alice")

    assert adapter._mention_entities(body) == [
        {
            "type": "mention",
            "text": "<at>alice</at>",
            "mentioned": {"id": "aad-alice", "name": "alice"},
        }
    ]


def test_mention_matching_ignores_case() -> None:
    adapter = _adapter(Alice="aad-alice")

    assert adapter.translate_outbound("hi @alice") == "hi <at>alice</at>"


def test_an_unknown_name_is_left_alone() -> None:
    # Agent names land here: an agent is not a Teams user, and Switch's own
    # addressing wants the plain `@name`. Marking it would render a mention
    # that highlights nobody.
    adapter = _adapter(alice="aad-alice")

    assert adapter.translate_outbound("ask @james about it") == ("ask @james about it")
    assert adapter._mention_entities("ask @james about it") == []


def test_a_name_repeated_gets_one_entity() -> None:
    adapter = _adapter(alice="aad-alice")
    body = adapter.translate_outbound("@alice ping @alice again")

    assert body.count("<at>alice</at>") == 2
    assert len(adapter._mention_entities(body)) == 1


def test_a_handle_with_a_space_in_it_is_still_a_mention() -> None:
    # The reported bug. Teams offers a display name for people whose principal
    # name we cannot read, so the handle we file them under is two words. A
    # matcher that stops at the space sees `@Louis` and finds nobody, and the
    # person gets flat text and no notification.
    adapter = _adapter(**{"Louis Amaudruz": "aad-louis"})
    body = adapter.translate_outbound("@Louis Amaudruz starting a session")

    assert body == "<at>Louis Amaudruz</at> starting a session"
    assert adapter._mention_entities(body) == [
        {
            "type": "mention",
            "text": "<at>Louis Amaudruz</at>",
            "mentioned": {"id": "aad-louis", "name": "Louis Amaudruz"},
        }
    ]


def test_the_longest_known_name_wins() -> None:
    # Both are addressable, so matching the shorter one first would tag the
    # wrong person and leave "Amaudruz" dangling as text.
    adapter = _adapter(**{"Louis": "aad-other", "Louis Amaudruz": "aad-louis"})

    assert adapter.translate_outbound("@Louis Amaudruz") == "<at>Louis Amaudruz</at>"
    assert adapter.translate_outbound("@Louis alone") == "<at>Louis</at> alone"


def test_a_known_name_is_not_matched_inside_a_longer_one() -> None:
    adapter = _adapter(ada="aad-ada")

    assert adapter.translate_outbound("@adaline wrote it") == "@adaline wrote it"


def test_a_name_learned_later_is_matched_from_then_on() -> None:
    # The matcher is built from the targets, so it has to be rebuilt when a
    # person is met for the first time mid-session.
    adapter = _adapter(alice="aad-alice")
    assert adapter.translate_outbound("hi @bob") == "hi @bob"

    adapter.prime_mention_targets({"bob": "aad-bob"})

    assert adapter.translate_outbound("hi @bob") == "hi <at>bob</at>"


def test_the_card_carries_mentions_where_teams_looks_for_them() -> None:
    # On a card the entities live under `msteams`, not on the activity.
    adapter = _adapter(alice="aad-alice")
    body = adapter.translate_outbound("hi @alice")

    activity = _run(adapter._message_activity("james", body, []))
    card = activity["attachments"][0]["content"]

    assert card["msteams"]["entities"][0]["mentioned"]["id"] == "aad-alice"


def test_a_card_with_no_mentions_carries_no_msteams_block() -> None:
    assert "msteams" not in agent_message_card(_RENDERING, "hello", [], [])


def test_a_sender_with_no_icon_gets_no_image_element() -> None:
    """An Image with no url is an invalid card, and Teams drops the whole post."""
    rendering = AgentRendering(
        field_label="james", body_label="james", icon_url=None, is_agent=True
    )
    card = agent_message_card(rendering, "hello", [], [])
    header = card["body"][0]
    assert [item["type"] for col in header["columns"] for item in col["items"]] == [
        "TextBlock"
    ]


# ── the app's own handle ─────────────────────────────────────────────────────


def test_the_app_is_named_in_words_not_in_slack_syntax() -> None:
    # This is the `<@28:11111111-…>` from the screenshot. Teams has no inline
    # syntax that turns its app id into a mention, so printing one at the
    # reader is strictly worse than saying "me".
    adapter = _adapter()

    rendered = adapter.render_app_mention("28:11111111-2222-3333-4444-555555555555")

    assert rendered == "me"
    assert "<@" not in rendered


# ── line breaks ──────────────────────────────────────────────────────────────


def _lines(body: str) -> list[tuple[str, str]]:
    """Every body block of the card, as (spacing, text)."""
    card = agent_message_card(_RENDERING, body, [], [])
    return [(str(block["spacing"]), str(block["text"])) for block in card["body"][1:]]


def test_a_single_newline_survives() -> None:
    # Adaptive Cards follow Markdown: one newline is whitespace. This is the
    # heading that ran into the sentence under it. It gets its break from a
    # block of its own, so the line beneath sits under it rather than a
    # paragraph away.
    assert _lines("**Heading:**\nbody") == [
        ("Small", "**Heading:**"),
        ("None", "body"),
    ]


def test_a_gap_the_body_asked_for_is_the_only_gap_there_is() -> None:
    assert _lines("one\ntwo\n\nthree") == [
        ("Small", "one"),
        ("None", "two"),
        ("Small", "three"),
    ]


def test_list_items_stay_in_one_block_so_they_stay_one_list() -> None:
    # Split a block apiece and each item is its own one-item list, which
    # restarts the numbering and indents each one separately.
    assert _lines("pick one:\n1. one\n2. two") == [
        ("Small", "pick one:"),
        ("None", "1. one\n2. two"),
    ]


def test_a_body_with_no_newlines_is_one_block() -> None:
    assert _lines("just a sentence") == [("Small", "just a sentence")]


def test_a_body_of_many_short_lines_is_not_refused_for_its_punctuation() -> None:
    """Five hundred short lines is about a thousand characters of message.

    Set a line to a block it was seventy kilobytes of JSON braces, past the
    connector's limit, and the whole message was refused — for the shape it
    was drawn in rather than for anything the sender wrote. Every line is
    still here and still on a line of its own; the gaps between them widen.
    """
    body = "\n".join(f"line {n}" for n in range(500))
    card = agent_message_card(_RENDERING, body, [], [])

    assert len(card["body"][1:]) == 1
    text = str(card["body"][1]["text"])
    assert text.startswith("line 0\n\nline 1\n\n")
    assert text.endswith("line 499")
    checked_payload("send", {"type": "message", "attachments": [card_attachment(card)]})


def test_a_body_short_enough_to_afford_its_blocks_still_gets_them() -> None:
    body = "\n".join(f"line {n}" for n in range(20))

    assert _lines(body)[:2] == [("Small", "line 0"), ("None", "line 1")]
    assert len(_lines(body)) == 20


def test_the_text_itself_is_left_alone() -> None:
    # The breaks are the card's doing, so nothing is written into the body to
    # get them — and `fallbackText`, which no card renders, is the body as the
    # agent wrote it.
    adapter = _adapter()
    body = "**Heading:**\nbody"

    assert adapter.translate_outbound(body) == body
    assert agent_message_card(_RENDERING, body, [], [])["fallbackText"].endswith(body)


def test_the_plain_text_seam_still_doubles_because_it_has_no_blocks() -> None:
    # An admin message is Teams speaking as itself: a plain-text activity, no
    # Adaptive Card, and so nowhere to put a line break but the text. A
    # paragraph gap per break is worse than a block and far better than the
    # run-on sentence this started as.
    assert _hard_wrap("**Heading:**\nbody") == "**Heading:**\n\nbody"
    assert _hard_wrap("one\n\ntwo") == "one\n\ntwo"


# ── code and tables ──────────────────────────────────────────────────────────


def _body(body: str) -> list[dict[str, Any]]:
    """The card's elements under the agent's header."""
    return list(agent_message_card(_RENDERING, body, [], [])["body"][1:])


def _texts(body: list[dict[str, Any]]) -> list[str]:
    return [str(element["text"]) for element in body if element["type"] == "TextBlock"]


def _cell_texts(table: dict[str, Any]) -> list[list[str]]:
    return [
        [cell["items"][0]["text"] for cell in row["cells"]] for row in table["rows"]
    ]


def test_a_fenced_block_is_one_code_block_in_its_language() -> None:
    """A TextBlock has no code: each line of the fence used to be a block of
    its own, backticks and all. Mobile draws no `CodeBlock`, so it gets the
    same code in a fixed-width font, which reads no markdown either."""
    card = agent_message_card(
        _RENDERING, "Run:\n```py\nprint(*args)\n  x = 1\n```\nthen", [], []
    )

    assert [e["type"] for e in card["body"][1:]] == [
        "TextBlock",
        "CodeBlock",
        "TextBlock",
    ]
    code = card["body"][2]
    assert code["codeSnippet"] == "print(*args)\n  x = 1"
    assert code["language"] == "Python"
    assert code["fallback"] == {
        "type": "RichTextBlock",
        "inlines": [
            {
                "type": "TextRun",
                "text": "print(*args)\n  x = 1",
                "fontType": "Monospace",
            }
        ],
    }
    assert card["version"] == "1.5"
    assert _texts(card["body"][1:]) == ["Run:", "then"]


def test_a_language_teams_does_not_highlight_is_plain_text() -> None:
    for fence in ("```", "```brainfuck", "~~~ text with words"):
        [code] = _body(f"{fence}\n+++\n{fence[:3]}")
        assert code["language"] == "PlainText", fence


def test_the_info_strings_first_word_names_the_language() -> None:
    [code] = _body("```TypeScript title=a.ts\nconst a = 1\n```")
    assert code["language"] == "TypeScript"


def test_a_fence_left_open_runs_to_the_end_as_code() -> None:
    body = _body("look:\n```bash\nls -la\n\necho done")

    assert [e["type"] for e in body] == ["TextBlock", "CodeBlock"]
    assert body[1]["codeSnippet"] == "ls -la\n\necho done"


def test_an_empty_fence_draws_nothing() -> None:
    assert _body("before\n```\n\n```\nafter") == [
        {"type": "TextBlock", "text": "before", "wrap": True, "spacing": "Small"},
        {"type": "TextBlock", "text": "after", "wrap": True, "spacing": "Small"},
    ]


def test_a_known_name_inside_a_fence_is_not_a_mention() -> None:
    adapter = _adapter(alice="aad-alice")
    body = adapter.translate_outbound("hi @alice\n```\nssh @alice\n```")

    assert body == "hi <at>alice</at>\n```\nssh @alice\n```"
    activity = _run(adapter._message_activity("james", body, []))
    card = activity["attachments"][0]["content"]
    assert card["body"][2]["codeSnippet"] == "ssh @alice"
    assert [e["text"] for e in card["msteams"]["entities"]] == ["<at>alice</at>"]


def test_a_markdown_table_is_a_table() -> None:
    """Padded to the header's width where a row is short and cut where it is
    long, as GitHub draws it, and aligned as the row of hyphens says."""
    card = agent_message_card(
        _RENDERING,
        "Status:\n| Service | p95 | Note |\n|:--|--:|:-:|\n| api | 120 |\n"
        "| web | 80 | ok | extra |\nafter",
        [],
        [],
    )

    assert card["version"] == "1.5"
    text, table, after = card["body"][1:]
    assert (text["text"], after["text"]) == ("Status:", "after")
    assert table["type"] == "Table"
    assert [c["horizontalCellContentAlignment"] for c in table["columns"]] == [
        "Left",
        "Right",
        "Center",
    ]
    assert _cell_texts(table) == [
        ["Service", "p95", "Note"],
        ["api", "120", ""],
        ["web", "80", "ok"],
    ]
    # Part of the version the card declares, so a client that draws the card
    # draws the table.
    assert "fallback" not in table


def test_a_table_without_outer_pipes_or_with_an_escaped_one_is_still_a_table() -> None:
    [table] = _body("a | b\n--- | ---\n`x \\| y` | 2")

    assert _cell_texts(table) == [["a", "b"], ["`x | y`", "2"]]


def test_a_mention_in_a_table_cell_still_pairs_with_its_entity() -> None:
    adapter = _adapter(alice="aad-alice")
    body = adapter.translate_outbound("| who |\n| --- |\n| @alice |")
    activity = _run(adapter._message_activity("james", body, []))
    card = activity["attachments"][0]["content"]

    assert _cell_texts(card["body"][1]) == [["who"], ["<at>alice</at>"]]
    assert card["msteams"]["entities"][0]["mentioned"]["id"] == "aad-alice"


def test_pipes_without_the_row_of_hyphens_stay_prose() -> None:
    body = _body("a | b\nc | d\n\nTitle | x\n---")

    assert all(e["type"] == "TextBlock" for e in body)
    assert _texts(body) == ["a | b", "c | d", "Title | x", "---"]


def test_a_header_and_hyphens_that_disagree_on_columns_stay_prose() -> None:
    assert _texts(_body("| a | b |\n| --- |")) == ["| a | b |", "| --- |"]


def test_a_table_inside_a_fence_is_code() -> None:
    [code] = _body("```\n| a | b |\n|---|---|\n| 1 | 2 |\n```")

    assert code["type"] == "CodeBlock"
    assert code["codeSnippet"] == "| a | b |\n|---|---|\n| 1 | 2 |"


def test_a_table_too_big_for_the_card_is_monospace_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drawn as a table it would push the card over what the connector
    accepts, and the whole message would be refused. As text every row is
    still there, in columns, and the card stays a card. A message that is
    posted has a table this long cut across several first
    (`test_teams_message_parts`), so this is the last resort."""
    rows = "\n".join(f"| row {n} | {n} |" for n in range(200))
    body = f"| name | n |\n| --- | --- |\n{rows}"

    with caplog.at_level(logging.WARNING):
        card = agent_message_card(_RENDERING, body, [], [])

    [plain] = card["body"][1:]
    assert plain["type"] == "RichTextBlock"
    assert plain["inlines"][0] == {
        "type": "TextRun",
        "text": body,
        "fontType": "Monospace",
    }
    assert "table in a Teams card is set as monospace text" in caplog.text
    checked_payload("send", {"type": "message", "attachments": [card_attachment(card)]})


def test_a_table_of_an_ordinary_size_is_drawn_as_one() -> None:
    rows = "\n".join(f"| svc-{n} | ok | {n * 10} ms | team-{n} |" for n in range(20))

    [table] = _body(f"| svc | state | p95 | owner |\n|---|---|---|---|\n{rows}")

    assert table["type"] == "Table"
    assert len(table["rows"]) == 21


@pytest.mark.parametrize(("rows", "columns"), [(20, 5), (40, 4)])
def test_a_medium_table_is_drawn_as_one(rows: int, columns: int) -> None:
    """The card's room is what is left of the activity once its body and
    the two previews beside it are counted, not a fixed share of it: a
    table this size makes a card well under half the limit."""
    header = "| " + " | ".join(f"column {c}" for c in range(columns)) + " |"
    lines = "\n".join(
        "| " + " | ".join(f"r{r} c{c}" for c in range(columns)) + " |"
        for r in range(rows)
    )
    body = f"{header}\n|{'---|' * columns}\n{lines}"

    card = agent_message_card(_RENDERING, body, [], [])

    [table] = card["body"][1:]
    assert table["type"] == "Table"
    assert len(table["rows"]) == rows + 1
    checked_payload(
        "send",
        {
            "type": "message",
            "summary": preview(body),
            "attachments": [card_attachment(card)],
        },
    )


def test_code_too_long_to_carry_twice_is_monospace_text_once() -> None:
    """The code goes once more as mobile's fallback, so past what the card
    can afford a `CodeBlock` would get the whole message refused."""
    code = "\n".join(f"line_{n} = {n}" for n in range(1500))
    body = f"```python\n{code}\n```"

    card = agent_message_card(_RENDERING, body, [], [])

    [plain] = card["body"][1:]
    assert plain["type"] == "RichTextBlock"
    assert plain["inlines"][0]["text"] == code
    checked_payload(
        "send",
        {
            "type": "message",
            "summary": preview(body),
            "attachments": [card_attachment(card)],
        },
    )


def test_a_card_with_only_prose_stays_at_the_base_version() -> None:
    assert agent_message_card(_RENDERING, "a | b", [], [])["version"] == "1.4"


# ── translated once, not twice ───────────────────────────────────────────────


def test_send_message_does_not_translate_again() -> None:
    # Callers of send_message translate first, by documented contract. The
    # adapter used to translate a second time, which is invisible while
    # translation is a no-op and corrupting the moment it is not — re-marking
    # text that was already marked.
    adapter = _adapter(alice="aad-alice")
    already = adapter.translate_outbound("hi @alice\nthere")

    activity = _run(adapter._message_activity("james", already, []))
    blocks = activity["attachments"][0]["content"]["body"][1:]

    assert [block["text"] for block in blocks] == ["hi <at>alice</at>", "there"]
    assert "<at><at>" not in already


# ── commands ─────────────────────────────────────────────────────────────────


def test_both_command_prefixes_name_the_same_command() -> None:
    # `/help` after an @mention of the app arrives as text, which is what the
    # app's mention menu inserts, so the two prefixes are the same thing.
    assert TeamsAdapter._command_name("!list-agents") == "list-agents"
    assert TeamsAdapter._command_name("/list-agents") == "list-agents"


def test_a_bare_word_is_not_mistaken_for_a_command_name() -> None:
    assert TeamsAdapter._command_name("list-agents") == "list-agents"


def test_the_invite_hint_offers_teams_menu_in_a_channel_or_group_chat() -> None:
    # Picked from Teams' `/` menu, never typed: a `/` typed at the start of a
    # message opens Teams' own menu rather than reaching Switch.
    adapter = _adapter()
    adapter._channel_type["19:grp@thread.v2"] = "group"

    for channel in ("19:c@thread.tacv2", "19:grp@thread.v2"):
        hint = adapter.slash_invite_hint(channel)
        assert hint is not None
        assert hint.startswith("`invite-agent` from Teams' `/` menu")
        assert "/invite-agent" not in hint


def test_the_invite_hint_offers_nothing_in_a_one_to_one_chat() -> None:
    # Teams' `/` menu has no app commands in a 1:1 chat.
    adapter = _adapter()
    adapter._channel_type["a:1personal"] = "direct"

    assert adapter.slash_invite_hint("a:1personal") is None
    assert _adapter().slash_invite_hint("a:1unknown") is None
