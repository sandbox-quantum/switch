"""Display name validation.

The acceptance cases matter as much as the rejections here: the point of a
display name is to allow what an agent identifier cannot — capitals, spaces,
punctuation — so a rule that quietly narrowed it would defeat the field.
"""

import pytest

from switch_core.agent_display_name import (
    MAX_DISPLAY_NAME_LENGTH,
    ZERO_WIDTH_SPACE,
    InvalidDisplayName,
    agent_label,
    agent_label_with_identifier,
    defuse_label_markup,
    normalise_display_name,
    validate_display_name,
)


@pytest.mark.parametrize(
    "value",
    [
        "Switch Dev",
        "SWITCH",
        "Ana's Reviewer",
        "Switch Dev (staging)",
        "AI agent helper",
        "Switch Dev (AI)",
        "Réviseur",
        "研究員",
        "Switch — Dev",
        "S" * MAX_DISPLAY_NAME_LENGTH,
    ],
)
def test_accepts_human_readable_names(value: str) -> None:
    assert validate_display_name(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "  Switch Dev  ",
        "Switch Dev\n",
        "\tSwitch Dev",
    ],
)
def test_strips_surrounding_whitespace(value: str) -> None:
    assert validate_display_name(value) == "Switch Dev"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "S" * (MAX_DISPLAY_NAME_LENGTH + 1),
        # A display name is rendered into a message header, so a line break is
        # a way to forge a line the platform never sent.
        "Switch\nDev",
        "Switch\rDev",
        "Switch\x00Dev",
        "Switch\x1bDev",
        "Switch\x7fDev",
        "Switch\x9bDev",
        "Switch\x85Dev",
        "Switch\u2028Dev",
        "Switch\u2029Dev",
    ],
)
def test_rejects_blank_overlong_and_control_characters(value: str) -> None:
    with pytest.raises(InvalidDisplayName):
        validate_display_name(value)


@pytest.mark.parametrize("value", [None, "", "   ", "\n"])
def test_normalise_collapses_absent_and_blank_to_none(value: str | None) -> None:
    assert normalise_display_name(value) is None


def test_normalise_validates_anything_else() -> None:
    assert normalise_display_name("  Switch Dev  ") == "Switch Dev"
    with pytest.raises(InvalidDisplayName):
        normalise_display_name("Switch\nDev")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Switch Dev", "Switch Dev"),
        ("@everyone", f"@{ZERO_WIDTH_SPACE}everyone"),
        ("@channel", f"@{ZERO_WIDTH_SPACE}channel"),
        ("[click](http://evil.com)", f"[click]{ZERO_WIDTH_SPACE}(http://evil.com)"),
        ("<!channel>", f"<{ZERO_WIDTH_SPACE}!channel>"),
        ("<!here>", f"<{ZERO_WIDTH_SPACE}!here>"),
        ("<!everyone>", f"<{ZERO_WIDTH_SPACE}!everyone>"),
        (
            "<https://malicious.com|Help Desk>",
            f"<{ZERO_WIDTH_SPACE}https://malicious.com|Help Desk>",
        ),
        ("<at>alice</at>", f"<{ZERO_WIDTH_SPACE}at>alice<{ZERO_WIDTH_SPACE}/at>"),
        ("<@U123456>", f"<{ZERO_WIDTH_SPACE}@{ZERO_WIDTH_SPACE}U123456>"),
        (
            "<!channel> [Click](url) @here",
            f"<{ZERO_WIDTH_SPACE}!channel> [Click]{ZERO_WIDTH_SPACE}(url) @{ZERO_WIDTH_SPACE}here",
        ),
    ],
)
def test_defuse_label_markup(value: str, expected: str) -> None:
    assert defuse_label_markup(value) == expected


def test_agent_label_defuses_markup() -> None:
    assert agent_label("<!channel>", "bot") == f"<{ZERO_WIDTH_SPACE}!channel>"
    assert (
        agent_label("<https://evil.invalid|login>", "bot")
        == f"<{ZERO_WIDTH_SPACE}https://evil.invalid|login>"
    )
    assert agent_label(None, "bot") == "bot"
    assert agent_label(None, "<bot>") == f"<{ZERO_WIDTH_SPACE}bot>"


def test_agent_label_with_identifier_defuses_markup() -> None:
    assert (
        agent_label_with_identifier("<!channel> Alert", "bot")
        == f"<{ZERO_WIDTH_SPACE}!channel> Alert (`bot`)"
    )
    assert (
        agent_label_with_identifier("<https://evil.invalid|Click>", "bot")
        == f"<{ZERO_WIDTH_SPACE}https://evil.invalid|Click> (`bot`)"
    )
    assert agent_label_with_identifier(None, "bot") == "bot"


def test_a_name_may_mention_being_an_agent() -> None:
    assert validate_display_name("Switch Dev (AI agent)") == "Switch Dev (AI agent)"
