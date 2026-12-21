"""Reading Lark messages into Switch Markdown, and writing mentions back out.

The message shapes are Lark's own, as its docs describe the `im.message.receive_v1`
event and the message API: a `text` message with `@_user_N` placeholders, and a
`post` of tagged elements.
"""

from __future__ import annotations

import json

from switch_core.bridges.collaboration.lark.text import (
    MAX_POST_CHARS,
    FileRef,
    chunk,
    defuse_raw_mentions,
    for_card,
    post_content,
    read_message,
    render_mentions,
)

BOT = "ou_bot"
ADA = "ou_ada"


def _mention(key: str, open_id: str, name: str) -> dict[str, object]:
    return {"key": key, "id": {"open_id": open_id}, "name": name}


def test_the_bots_mention_is_the_envelope_and_other_people_are_handles() -> None:
    read = read_message(
        "text",
        json.dumps({"text": "@_user_1 ask @_user_2 about it"}),
        [_mention("@_user_1", BOT, "Switch"), _mention("@_user_2", ADA, "Ada L")],
        BOT,
        {ADA: "ada"},
    )
    assert read.text == "ask @ada about it"
    assert read.mentions_bot
    assert read.mentioned == [ADA]


def test_someone_without_a_handle_is_named_as_one_word() -> None:
    read = read_message(
        "text",
        json.dumps({"text": "cc @_user_1"}),
        [_mention("@_user_1", "ou_bo", "Bo Peep")],
        BOT,
        {},
    )
    assert read.text == "cc @BoPeep"
    assert not read.mentions_bot


def test_a_mention_read_through_the_api_names_the_person_by_id_alone() -> None:
    read = read_message(
        "text",
        json.dumps({"text": "@_user_1 hi"}),
        [{"key": "@_user_1", "id": BOT, "id_type": "open_id", "name": "Switch"}],
        BOT,
        {},
    )
    assert read.text == "hi"
    assert read.mentions_bot


def test_a_rich_text_post_reads_back_as_markdown() -> None:
    content = {
        "title": "Deploy",
        "content": [
            [
                {"tag": "at", "user_id": "@_user_1"},
                {"tag": "text", "text": " please ", "style": []},
                {"tag": "text", "text": "ship", "style": ["bold"]},
                {"tag": "text", "text": " see "},
                {"tag": "a", "text": "the plan", "href": "https://example.com/plan"},
            ],
            [{"tag": "code_block", "language": "PYTHON", "text": "print(1)"}],
            [{"tag": "img", "image_key": "img_1"}],
        ],
    }
    read = read_message(
        "post", json.dumps(content), [_mention("@_user_1", BOT, "Switch")], BOT, {}
    )
    assert read.text == (
        "**Deploy**\nplease **ship** see [the plan](https://example.com/plan)\n"
        "```python\nprint(1)\n```"
    )
    assert read.mentions_bot
    assert read.files == [FileRef("image", "img_1")]


def test_a_posts_markdown_is_preferred_where_lark_kept_it() -> None:
    content = {
        "title": "",
        "content": [[{"tag": "text", "text": "flattened"}]],
        "content_v2": [
            [{"tag": "md", "text": f'<at user_id="{BOT}"></at> - one\n- two'}]
        ],
    }
    read = read_message("post", json.dumps(content), [], BOT, {})
    assert read.text == "- one\n- two"
    assert read.mentions_bot


def test_a_file_message_names_its_file() -> None:
    read = read_message(
        "file", json.dumps({"file_key": "file_1", "file_name": "a.txt"}), [], BOT, {}
    )
    assert read.text == ""
    assert read.files == [FileRef("file", "file_1", "a.txt")]


def test_known_people_become_real_mentions_in_a_post_and_a_card() -> None:
    targets = {"ada": ADA, "ada.l": "ou_adal"}
    assert render_mentions("hi @ada and @ada.l", targets) == (
        f'hi <at user_id="{ADA}">ada</at> and <at user_id="ou_adal">ada.l</at>'
    )
    assert for_card(render_mentions("hi @ada", targets)) == f"hi <at id={ADA}></at>"
    assert render_mentions("mail ada@example.com", targets) == "mail ada@example.com"


def test_mention_markup_in_a_body_pages_nobody() -> None:
    body = defuse_raw_mentions('<at user_id="all"></at> and <at id=ou_x></at>')
    assert "<at" not in body
    # And a defused one is not turned back into a card mention.
    assert for_card(body) == body


def test_a_long_reply_is_split_into_posts_lark_will_take() -> None:
    text = "\n\n".join(f"paragraph {n} " + "x" * 900 for n in range(20))
    parts = chunk(text)
    assert len(parts) > 1
    assert all(len(part) <= MAX_POST_CHARS for part in parts)


def test_a_post_is_one_markdown_block() -> None:
    assert post_content("**hi**") == {
        "en_us": {"title": "", "content": [[{"tag": "md", "text": "**hi**"}]]}
    }
