"""A Discord thread made for a message is named from its text as people read
it, never from the raw mention markup Discord stores."""

from __future__ import annotations

from types import SimpleNamespace

from switch_core.bridges.collaboration.discord.adapter import _thread_title


def test_mentions_read_as_names_and_unresolved_ones_are_dropped() -> None:
    resolved = SimpleNamespace(clean_content="@writer draft the launch notes")
    assert _thread_title(resolved) == "@writer draft the launch notes"
    unresolved = SimpleNamespace(clean_content="<@&123456> <#99>  please   look <@!42>")
    assert _thread_title(unresolved) == "please look"
    assert _thread_title(SimpleNamespace(clean_content="x" * 80)) == "x" * 60
    assert _thread_title(SimpleNamespace(clean_content="<@&1>")) == ""


def _title(text: str) -> str:
    return _thread_title(SimpleNamespace(clean_content=text))


def test_markdown_reads_as_plain_text() -> None:
    assert _title("**Deploy** the `api` to __staging__") == "Deploy the api to staging"
    assert _title("~~old~~ ||secret|| *new* _plan_") == "old secret new plan"
    assert _title("# Release notes\n> quoted\n- first item") == (
        "Release notes quoted first item"
    )
    assert _title("see [the doc](https://example.com/doc) first") == (
        "see the doc first"
    )
    assert _title("```python\nprint(1)\n```") == "python print(1)"


def test_a_word_keeps_its_own_underscores_and_asterisks() -> None:
    assert _title("rename my_var and compute 2*3") == "rename my_var and compute 2*3"


def test_leading_emoji_are_dropped_and_later_ones_kept() -> None:
    assert _title("⚙️ Running the build") == "Running the build"
    assert _title("👋🏽 hello 🎉 team") == "hello 🎉 team"
    assert _title("<:party:123> <a:wave:456> **hi** <@&7>") == "hi"


def test_a_title_cut_at_the_limit_ends_on_text() -> None:
    assert _title("word " * 20) == ("word " * 12).rstrip()
