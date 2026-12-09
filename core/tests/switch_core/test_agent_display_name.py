"""Display name validation.

The acceptance cases matter as much as the rejections here: the point of a
display name is to allow what an agent identifier cannot — capitals, spaces,
punctuation — so a rule that quietly narrowed it would defeat the field.
"""

import pytest

from switch_core.agent_display_name import (
    AI_AGENT_LABEL,
    MAX_DISPLAY_NAME_LENGTH,
    ZERO_WIDTH_SPACE,
    InvalidDisplayName,
    agent_label,
    agent_label_with_identifier,
    defuse_label_markup,
    normalise_display_name,
    validate_display_name,
    with_ai_agent_label,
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
    assert (
        agent_label("<!channel>", "bot") == f"<{ZERO_WIDTH_SPACE}!channel> (AI agent)"
    )
    assert (
        agent_label("<https://evil.invalid|login>", "bot")
        == f"<{ZERO_WIDTH_SPACE}https://evil.invalid|login> (AI agent)"
    )
    assert agent_label(None, "bot") == "bot (AI agent)"
    assert agent_label(None, "<bot>") == f"<{ZERO_WIDTH_SPACE}bot> (AI agent)"


def test_agent_label_with_identifier_defuses_markup() -> None:
    assert (
        agent_label_with_identifier("<!channel> Alert", "bot")
        == f"<{ZERO_WIDTH_SPACE}!channel> Alert (AI agent) (`bot`)"
    )
    assert (
        agent_label_with_identifier("<https://evil.invalid|Click>", "bot")
        == f"<{ZERO_WIDTH_SPACE}https://evil.invalid|Click> (AI agent) (`bot`)"
    )
    assert agent_label_with_identifier(None, "bot") == "bot (AI agent)"


@pytest.mark.parametrize("name", ["[x", "x [", "@", "<", "x <", "<at>", "]"])
def test_markup_in_a_name_cannot_reach_into_the_label(name: str) -> None:
    """The label goes on after the defusal, so it is the same characters
    whatever the name ends with, and appears exactly once."""
    for written in (agent_label(name, "bot"), agent_label_with_identifier(name, "bot")):
        assert written.count(AI_AGENT_LABEL) == 1
        assert f"{defuse_label_markup(name)} {AI_AGENT_LABEL}" in written


@pytest.mark.parametrize(
    "value",
    [
        "Switch Dev (AI agent)",
        "(AI agent)",
        "Switch Dev (ai AGENT)",
        "Switch Dev (AI   agent)",
        # Fullwidth parentheses fold to the ASCII ones.
        "Switch Dev \uff08AI agent\uff09",
        "(AI agent) Switch Dev",
        # Zero-width and joiner characters slipped into the label.
        "Switch Dev (AI\u200bagent)",
        "Switch Dev (AI \u200bagent)",
        "Switch Dev (\u2060AI agent)",
        "Switch Dev (A\u200dI agent\ufeff)",
        "Switch Dev (AIagent)",
    ],
)
def test_rejects_a_name_carrying_the_ai_agent_label(value: str) -> None:
    """Switch adds the label to every agent post; a name carrying it would
    double it, or let a name pass the label off as part of itself."""
    with pytest.raises(InvalidDisplayName, match="AI agent"):
        validate_display_name(value)


def test_the_label_follows_the_name() -> None:
    assert with_ai_agent_label("Switch Dev", None) == f"Switch Dev {AI_AGENT_LABEL}"
    assert with_ai_agent_label("Switch Dev", 80) == "Switch Dev (AI agent)"


def test_a_long_name_is_cut_and_the_label_kept() -> None:
    labelled = with_ai_agent_label("S" * 100, 64)
    assert len(labelled) == 64
    assert labelled.endswith(f"… {AI_AGENT_LABEL}")
    assert labelled.startswith("S" * 52)


def test_a_name_that_just_fits_is_not_cut() -> None:
    name = "S" * (64 - len(f" {AI_AGENT_LABEL}"))
    assert with_ai_agent_label(name, 64) == f"{name} {AI_AGENT_LABEL}"


def test_a_field_too_short_for_the_label_is_refused() -> None:
    with pytest.raises(ValueError):
        with_ai_agent_label("Switch Dev", 10)
